import tests  # noqa: F401  isort: skip

import unittest
from contextlib import ExitStack, nullcontext
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

from bson import ObjectId
from quart import Blueprint, Quart

from app.routes.auth import anilist, helpers, mal, signin_choice, simkl, tracker_claims, tracker_transfers
from app.routes.auth.access import PROOF
from app.routes.auth.blueprint import auth_bp
from app.services.db import account_cleanup, playback_grants, users
from app.services.secret_fields import UnreadableSecret
from tests.phase7b_test_support import Browser
from tests.test_playback_and_kitsu_claims import _ReplaceableDocuments

OLD, NEW = "old-account", "new-account"


class TestSigninAccountPicker(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.patches = ExitStack()
        self.addCleanup(lambda: self.patches.close())
        self.reset()

    def reset(self):
        self.patches.close()
        self.patches = ExitStack()
        self.db = _ReplaceableDocuments()
        self.users = self.db.get_collection("users")
        self.claims = self.db.get_collection(helpers.CLAIMS)
        self.transfers = self.db.get_collection(tracker_transfers.TRANSFERS)
        self.transfers.insert_many = lambda jobs: [self.transfers.insert_one(job) for job in jobs]
        self.users.insert_one({
            "_id": ObjectId.from_datetime(datetime(2026, 3, 5, tzinfo=UTC)), "uid": OLD, "anilist_id": "18",
            "anilist_token": "old-token", "anilist_username": "viewer", "mal_id": "27", "mal_access_token": "m",
            "mal_refresh_token": "mr", "name": "maluser", "simkl_id": "55", "simkl_access_token": "s",
            "manifest_token": "old-install", "catalogs": ["mine"], "enable_catalogs": False,
            "last_sync": {"mal": {"at": datetime(2026, 12, 9), "title": "Failed", "status": "error",
                                  "last_ok_at": datetime(2026, 12, 1), "last_ok_title": "Older"},
                          "anilist": {"at": datetime(2026, 12, 3), "last_ok_at": datetime(2026, 12, 3),
                                      "last_ok_title": "Frieren"}},
        })
        self.users.insert_one({
            "_id": "custom-id", "uid": NEW, "anilist_id": 18, "anilist_token": "new-token", "mal_id": 27,
            "simkl_id": "55", "manifest_token": "new-install", "created_at": datetime(2026, 9, 9),
        })
        self.db.get_collection(playback_grants.AUTHORITY).insert_one({"_id": OLD, "ids": {"mal": "27", "anilist": "18"}})
        self.browser = Browser()
        self.app = Quart(__name__)
        self.app.secret_key = "test"
        ui = Blueprint("ui", __name__)
        ui.add_url_rule("/configure", endpoint="configure", view_func=lambda: "settings")
        ui.add_url_rule("/", endpoint="index", view_func=lambda: "home")
        self.app.register_blueprint(ui)
        self.app.register_blueprint(auth_bp)
        for module in (helpers, signin_choice, tracker_transfers, playback_grants, tracker_claims):
            self.patches.enter_context(patch.object(module, "db", self.db))
        for module in (users, playback_grants):
            self.patches.enter_context(patch.object(module, "users_collection", self.users))
        for module in (helpers, tracker_transfers, playback_grants):
            self.patches.enter_context(patch.object(module, "account_lock", side_effect=lambda *a, **k: nullcontext()))
        for module in (anilist, mal, simkl, signin_choice):
            self.patches.enter_context(patch.object(module, "session", self.browser))
        for module in (anilist, mal, simkl):
            self.patches.enter_context(patch.object(module, "invalidate_user_watchlist_cache"))
        self.patches.enter_context(patch.object(tracker_transfers, "claim_kitsu_lease", return_value="lease"))
        self.patches.enter_context(patch.object(tracker_transfers, "release_kitsu_lease"))
        self.revoked = self.patches.enter_context(patch.object(tracker_transfers, "schedule_simkl_revocation"))
        self.page = self.patches.enter_context(patch.object(signin_choice, "render_template", AsyncMock(return_value="page")))

    async def signin(self, intent="signin", **fields):
        state = helpers.start_tracker_attempt(self.browser, "anilist", intent, **fields)
        with patch.object(anilist.al_api, "get_viewer", AsyncMock(return_value={"id": 18, "name": "viewer"})):
            async with self.app.test_request_context("/anilist-save", method="POST", form={"state": state, "token": "fresh"}):
                return await anilist.anilist_save.__wrapped__()

    async def show(self, keep=None):
        self.page.reset_mock()
        async with self.app.test_request_context("/choose-account" + (f"?keep={keep}" if keep is not None else "")):
            result = await signin_choice.signin_account_choice.__wrapped__()
        return self.page.call_args.kwargs if self.page.called else result

    async def pick(self, form):
        async with self.app.test_request_context("/choose-account", method="POST", form=form):
            return await signin_choice.keep_signin_account.__wrapped__()

    async def form(self, index):
        page = await self.show(index)
        return {"choice": page["keep"]["choice"], "csrf_token": page["keep"]["csrf"], "confirmation": page["confirmation"]}

    def uids(self):
        return {row["uid"] for row in self.users.rows}

    def on_accounts(self, provider, identity):
        return {row["uid"] for row in self.users.find(helpers._identity_query(provider, identity))}

    async def test_pages_describe_accounts_without_ids_or_tokens(self):
        payload, status = await self.signin()
        self.assertEqual((payload, status), ({"ok": False, "claim_url": "/choose-account"}, 409))
        self.assertNotIn("user", self.browser)
        self.assertNotIn("fresh", str(self.browser))
        page = await self.show()
        old, new = page["accounts"]
        self.assertIsNone(page["keep"])
        self.assertEqual((old["created"], new["created"]), ("5 Mar 2026", "9 Sep 2026"))
        self.assertEqual(old["also"], ["MyAnimeList (maluser)", "Simkl"])
        self.assertEqual((old["synced"], old["latest"], new["synced"], new["latest"]), ("3 Dec 2026", True, None, False))
        for text in (str(page), str(await self.show(0))):
            for hidden in ("fresh", "old-token", OLD, NEW, "old-install"):
                self.assertNotIn(hidden, text)
        self.assertEqual(self.uids(), {OLD, NEW})

    async def test_other_account_without_another_login_is_deleted(self):
        before = self.users.find_one({"uid": OLD})
        await self.signin()
        (other,) = (await self.show(0))["others"]
        self.assertEqual((other["number"], other["deleted"], other["logins"]), (2, True, []))
        response = await self.pick(await self.form(0))
        self.assertEqual((response.status_code, response.headers["Location"]), (303, "/configure#install"))
        self.assertEqual(self.uids(), {OLD})
        user = self.users.find_one({"uid": OLD})
        self.assertEqual(user["anilist_token"], "fresh")
        for field in ("manifest_token", "catalogs", "mal_access_token", "simkl_access_token", "enable_catalogs"):
            self.assertEqual(user.get(field), before.get(field))
        self.assertEqual(self.browser["user"], {"uid": OLD})
        self.assertTrue(playback_grants.owns_account(user, self.browser[PROOF]))
        self.assertFalse(self.claims.rows or self.transfers.rows)
        self.browser.clear()
        self.assertTrue((await self.signin())["ok"])

    async def test_other_account_with_another_login_only_loses_the_tracker(self):
        await self.signin()
        (other,) = (await self.show(1))["others"]
        self.assertEqual((other["deleted"], other["removed"], other["logins"]), (False, ["AniList"], ["MyAnimeList", "Simkl"]))
        response = await self.pick(await self.form(1))
        self.assertEqual(response.headers["Location"], "/configure#accounts")
        old, new = (self.users.find_one({"uid": uid}) for uid in (OLD, NEW))
        self.assertEqual((old["mal_access_token"], old["manifest_token"], old["catalogs"]), ("m", "old-install", ["mine"]))
        for field in ("anilist_id", "anilist_token", "anilist_username"):
            self.assertNotIn(field, old)
        self.assertEqual(new["anilist_token"], "fresh")
        self.assertEqual(self.on_accounts("anilist", "18"), {NEW})
        self.assertFalse(self.transfers.rows)

    async def test_every_tracker_both_accounts_share_ends_up_on_one(self):
        self.users.update_one({"uid": NEW}, {"$set": {"mal_access_token": "new-mal"}})
        await self.signin()
        (other,) = (await self.show(1))["others"]
        self.assertEqual((other["removed"], other["logins"]), (["AniList", "MyAnimeList"], ["Simkl"]))
        await self.pick(await self.form(1))
        self.assertEqual(self.on_accounts("anilist", "18"), {NEW})
        self.assertEqual(self.on_accounts("mal", "27"), {NEW})
        self.assertEqual(self.users.find_one({"uid": NEW})["mal_access_token"], "new-mal")
        self.assertEqual(self.users.find_one({"uid": OLD})["simkl_access_token"], "s")

    async def test_connected_app_login_keeps_the_other_account(self):
        self.db.get_collection("stremio_user_grants").insert_one({
            "_id": NEW, "identity": "app", "link_id": "l", "login_enabled": True})
        await self.signin()
        (other,) = (await self.show(0))["others"]
        self.assertEqual((other["deleted"], other["logins"]), (False, ["Stremio"]))
        await self.pick(await self.form(0))
        self.assertEqual(self.uids(), {OLD, NEW})
        self.assertEqual(self.on_accounts("anilist", "18"), {OLD})
        self.assertIsNotNone(self.db.get_collection("stremio_user_grants").find_one({"_id": NEW}))

    async def test_three_accounts_end_as_one(self):
        self.users.insert_one({"_id": "t", "uid": "third", "anilist_id": "18", "anilist_token": "t", "manifest_token": "t"})
        await self.signin()
        self.assertEqual([row["deleted"] for row in (await self.show(0))["others"]], [True, True])
        await self.pick(await self.form(0))
        self.assertEqual(self.uids(), {OLD})
        self.assertEqual(self.users.find_one({"uid": OLD})["anilist_token"], "fresh")
        self.assertFalse(self.transfers.rows)

    async def test_account_named_after_the_tracker_cannot_be_split(self):
        self.users.update_one({"uid": OLD}, {"$set": {"uid": "al_18"}})
        pins = self.db.get_collection(playback_grants.AUTHORITY)
        pins.delete_many({})
        await self.signin()
        page = await self.show(1)
        self.assertTrue(page["blocked"])
        before = self.users.find({})
        await self.pick(await self.form(1))
        self.assertEqual(self.users.find({}), before)
        self.browser.clear()
        await self.signin()
        await self.pick(await self.form(0))
        self.assertEqual(self.uids(), {"al_18"})

    async def test_old_style_account_now_on_another_tracker_cannot_be_split_either(self):
        self.users.update_one({"uid": OLD}, {"$set": {"uid": "al_77"}})
        self.db.get_collection(playback_grants.AUTHORITY).insert_one({"_id": "al_77", "ids": {"anilist": "18"}})
        await self.signin()
        self.assertTrue((await self.show(1))["blocked"])

    async def test_shared_tracker_stays_when_the_kept_account_has_no_working_login_for_it(self):
        for extra in ({}, {"mal_access_token": "x", "mal_token_expired": 1}, {"mal_access_token": UnreadableSecret("unreadable")},
                      {"mal_access_token": "x", "mal_expires_at": datetime(2020, 1, 1)}):
            with self.subTest(extra=list(extra)):
                self.reset()
                self.users.update_one({"uid": NEW}, {"$set": extra})
                await self.signin()
                (other,) = (await self.show(1))["others"]
                self.assertEqual((other["removed"], other["logins"]), (["AniList"], ["MyAnimeList", "Simkl"]))

    async def test_login_lost_by_the_kept_account_at_the_last_moment_stops_it(self):
        self.users.update_one({"uid": NEW}, {"$set": {"mal_access_token": "x"}})
        await self.signin()
        form, before = await self.form(1), self.users.find_one({"uid": OLD})
        real = signin_choice.prepare_transfer

        def lose(*args, **kwargs):
            self.users.update_one({"uid": NEW}, {"$unset": {"mal_access_token": ""}})
            return real(*args, **kwargs)

        with patch.object(signin_choice, "prepare_transfer", side_effect=lose):
            self.assertEqual((await self.pick(form)).headers["Location"], "/")
        self.assertEqual(self.users.find_one({"uid": OLD}), before)
        self.assertFalse(self.transfers.rows)

    async def test_steps_run_in_order_and_go_together(self):
        self.users.insert_one({"_id": "t", "uid": "third", "anilist_id": "18", "anilist_token": "t", "manifest_token": "t"})
        for changed in (False, True):
            with self.subTest(changed=changed):
                await self.signin()
                form = await self.form(0)
                with patch.object(signin_choice, "complete_transfer", side_effect=RuntimeError("stopped")):
                    await self.pick(form)
                self.assertEqual((len(self.transfers.rows), len(self.uids())), (2, 3))
                self.transfers.rows.reverse()
                self.browser.clear()
                if not changed:
                    # The first step can't go ahead any more: its account changed, so nothing is left behind.
                    self.users.update_one({"uid": NEW}, {"$set": {"simkl_id": "77"}})
                    payload, _ = await self.signin()
                    self.assertFalse(self.transfers.rows)
                    self.assertEqual(self.uids(), {OLD, NEW, "third"})
                else:
                    self.assertTrue((await self.signin())["ok"])
                    self.assertEqual(self.on_accounts("anilist", "18"), {OLD})
                    self.assertFalse(self.transfers.rows)

    async def test_login_added_to_the_kept_account_after_the_confirm_page_stops_it(self):
        self.users.update_one({"uid": OLD}, {"$unset": {"simkl_id": "", "simkl_access_token": ""}})
        await self.signin()
        form = await self.form(1)
        self.assertFalse((await self.show(1))["others"][0]["deleted"])
        self.users.update_one({"uid": NEW}, {"$set": {"mal_access_token": "x"}})
        before = self.users.find({})
        self.assertEqual((await self.pick(form)).headers["Location"], "/")
        self.assertEqual(self.users.find({}), before)

    async def test_kitsu_link_counts_as_a_way_to_sign_in(self):
        self.users.update_one({"uid": NEW}, {"$set": {"kitsu_user_id": "9"}})
        await self.signin()
        (other,) = (await self.show(0))["others"]
        self.assertEqual((other["deleted"], other["logins"]), (False, ["Kitsu"]))

    async def test_three_accounts_interrupted_after_the_first_still_end_as_chosen(self):
        self.users.insert_one({"_id": "t", "uid": "third", "anilist_id": "18", "anilist_token": "t", "manifest_token": "t"})
        await self.signin()
        form = await self.form(0)
        real, calls = signin_choice.complete_transfer, []

        def stop(job):
            calls.append(job)
            if len(calls) > 1:
                raise RuntimeError("stopped")
            return real(job)

        with patch.object(signin_choice, "complete_transfer", side_effect=stop):
            await self.pick(form)
        self.assertEqual((len(self.transfers.rows), len(self.uids())), (1, 2))
        self.browser.clear()
        self.assertTrue((await self.signin())["ok"])
        self.assertEqual((self.uids(), self.browser["user"]), ({OLD}, {"uid": OLD}))
        self.assertFalse(self.transfers.rows)

    async def test_mal_and_simkl_callbacks_offer_the_choice(self):
        state = helpers.start_tracker_attempt(self.browser, "mal", "signin", verifier="v")
        with (
            patch.object(mal.mal_api, "get_access_token", AsyncMock(return_value={
                "access_token": "fresh-access", "refresh_token": "fresh-refresh", "expires_in": 1200})),
            patch.object(mal.mal_api, "get_user_details", AsyncMock(return_value={"id": 27, "name": "maluser"})),
        ):
            async with self.app.test_request_context(f"/callback?state={state}&code=c"):
                response = await mal.mal_callback.__wrapped__()
        self.assertEqual((response.status_code, response.headers["Location"]), (303, "/choose-account"))
        await self.pick(await self.form(1))
        user = self.users.find_one({"uid": NEW})
        self.assertEqual((user["mal_access_token"], user["mal_refresh_token"]), ("fresh-access", "fresh-refresh"))
        self.assertEqual(self.on_accounts("mal", "27"), {NEW})

        self.browser.clear()
        self.users.update_one({"uid": NEW}, {"$set": {"simkl_refresh_token": "previous"}})
        self.users.update_one({"uid": OLD}, {"$set": {"simkl_refresh_token": "others"}})
        state = helpers.start_tracker_attempt(self.browser, "simkl", "signin", version="v2", verifier="v", redirect_uri="u")
        grant = {"simkl_access_token": "fresh-simkl", "simkl_refresh_token": "fresh-simkl-refresh", "simkl_scope": "media:write"}
        with (
            patch.object(simkl.simkl_api, "exchange_v2_code", AsyncMock(return_value={})),
            patch.object(simkl.simkl_api, "v2_token_fields", return_value=grant),
            patch.object(simkl.simkl_api, "get_user_details", AsyncMock(return_value={"account": {"id": 55}})),
        ):
            async with self.app.test_request_context(f"/simkl-callback?state={state}&code=c&iss=https%3A%2F%2Fsimkl.com"):
                response = await simkl.simkl_callback.__wrapped__()
        self.assertEqual(response.headers["Location"], "/choose-account")
        await self.pick(await self.form(1))
        self.assertEqual(self.users.find_one({"uid": NEW})["simkl_access_token"], "fresh-simkl")
        self.assertEqual(self.on_accounts("simkl", "55"), {NEW})
        self.assertEqual({token for call in self.revoked.call_args_list for token in call.args}, {"previous", "others"})

    async def test_wrong_foreign_expired_and_replayed_choices_change_nothing(self):
        await self.signin()
        good, before = await self.form(0), self.users.find({})
        for form in ({**good, "choice": "1"}, {**good, "choice": "7"}, {**good, "csrf_token": ""},
                     {**good, "csrf_token": "é"}, {**good, "confirmation": "é"}, {}):
            self.assertEqual((await self.pick(form))[1], 403)
        binding = self.browser["tracker_attempt_binding"]
        self.browser["tracker_attempt_binding"] = "foreign"
        self.assertEqual((await self.pick(good)).headers["Location"], "/")
        self.browser["tracker_attempt_binding"] = binding
        self.claims.update_one({}, {"$set": {"expires_at": datetime.now(UTC) - timedelta(seconds=1)}})
        self.assertEqual((await self.pick(good)).headers["Location"], "/")
        self.assertEqual((await self.show()).headers["Location"], "/")
        self.claims.update_one({}, {"$set": {"expires_at": datetime.now(UTC) + timedelta(minutes=1)}})
        self.assertEqual((self.users.find({}), "user" in self.browser), (before, False))
        saved = dict(self.browser)
        await self.pick(good)
        after = self.users.find({})
        self.browser.clear()
        self.browser.update(saved)
        self.assertEqual((await self.pick(good)).headers["Location"], "/")
        self.assertEqual((self.users.find({}), "user" in self.browser), (after, False))

    async def test_without_the_confirm_page_nothing_is_deleted(self):
        await self.signin()
        form = await self.form(0)
        await self.pick({**form, "confirmation": ""})
        self.assertEqual(self.uids(), {OLD, NEW})
        self.assertNotIn("user", self.browser)
        self.assertFalse(self.claims.rows)

    async def test_anything_that_changed_after_the_confirm_page_stops_it(self):
        changes = (
            lambda: self.users.update_one({"uid": NEW}, {"$set": {"simkl_id": "77", "simkl_access_token": "x"}}),
            lambda: self.db.get_collection("nuvio_user_grants").insert_one({"_id": NEW, "identity": "n", "link_id": "n", "login_enabled": True}),
            lambda: self.users.update_one({"uid": OLD}, {"$set": {"anilist_id": "99"}}),
            lambda: self.users.insert_one({"_id": "late", "uid": "late", "anilist_id": "18", "anilist_token": "x"}),
        )
        for change in changes:
            with self.subTest(change=changes.index(change)):
                self.reset()
                await self.signin()
                form = await self.form(0)
                change()
                before = self.users.find({})
                self.assertEqual((await self.pick(form)).headers["Location"], "/")
                self.assertEqual(self.users.find({}), before)
                self.assertNotIn("user", self.browser)
                self.assertFalse(self.claims.rows)

    async def test_interrupted_work_is_finished_at_the_next_sign_in(self):
        for index, name, left in ((0, "_attach_tracker", {OLD}), (1, "_detach_tracker", {OLD, NEW})):
            with self.subTest(name=name):
                self.reset()
                await self.signin()
                form = await self.form(index)
                with patch.object(tracker_transfers, name, side_effect=RuntimeError("stopped")):
                    self.assertEqual((await self.pick(form)).headers["Location"], "/")
                self.assertEqual(len(self.transfers.rows), 1)
                self.browser.clear()
                self.assertTrue((await self.signin())["ok"])
                self.assertEqual(self.uids(), left)
                self.assertEqual(self.on_accounts("anilist", "18"), {(OLD, NEW)[index]})
                self.assertFalse(self.transfers.rows)

    async def test_page_leaves_out_an_account_that_lost_the_tracker(self):
        await self.signin()
        self.users.update_one({"uid": OLD}, {"$set": {"anilist_id": "99"}})
        page = await self.show()
        self.assertEqual([account["choice"] for account in page["accounts"]], ["1"])
        self.assertNotIn("maluser", str(page))
        self.assertEqual((await self.show(1))["others"], [])
        await self.pick(await self.form(1))
        self.assertEqual(self.browser["user"], {"uid": NEW})
        self.assertEqual(self.uids(), {OLD, NEW})

    async def test_choice_gets_a_new_session_and_binding_and_replaces_an_older_one(self):
        await self.signin()
        first, binding = self.browser[helpers.CLAIM_SESSION_KEY], self.browser["tracker_attempt_binding"]
        self.assertEqual(self.browser.rotations, 1)
        await self.signin()
        self.assertEqual(self.browser.rotations, 2)
        self.assertNotEqual(self.browser["tracker_attempt_binding"], binding)
        self.assertEqual(len(self.claims.rows), 1)
        self.assertNotEqual(self.claims.rows[0]["_id"], first)

    def test_old_uid_does_not_count_when_the_account_is_pinned_to_another_tracker(self):
        self.users.insert_one({"_id": "p", "uid": "al_18", "manifest_token": "p"})
        pins = self.db.get_collection(playback_grants.AUTHORITY)
        self.assertEqual(self.on_accounts("anilist", "18"), {OLD, NEW, "al_18"})
        pins.insert_one({"_id": "al_18", "ids": {"anilist": "18"}})
        self.assertEqual(self.on_accounts("anilist", "18"), {OLD, NEW, "al_18"})
        pins.update_one({"_id": "al_18"}, {"$set": {"ids.anilist": "99"}})
        self.assertEqual(self.on_accounts("anilist", "18"), {OLD, NEW})

    async def test_transfer_panel_and_picker_ignore_each_other(self):
        await self.signin()
        self.assertIsNone(tracker_claims.pending_tracker_claim(self.browser, self.users.find_one({"uid": OLD})))
        self.claims.update_one({}, {"$set": {"current_uid": OLD}})
        self.claims.rows[0].pop("account_uids")
        self.assertIsNone(signin_choice._pending(self.browser))

    async def test_unreadable_saved_login_changes_nothing(self):
        await self.signin()
        form, before = await self.form(0), self.users.find({})
        with patch.object(signin_choice, "has_unreadable", return_value=True):
            self.assertEqual((await self.pick(form)).headers["Location"], "/")
        self.assertEqual(self.users.find({}), before)
        self.assertNotIn("user", self.browser)

    async def test_busy_account_can_be_tried_again(self):
        await self.signin()
        form = await self.form(0)
        with patch.object(playback_grants, "account_lock", side_effect=playback_grants.LinkConflict()):
            self.assertEqual((await self.pick(form)).headers["Location"], "/choose-account")
        self.users.update_one({"uid": NEW}, {"$set": {"mal_refresh_lock_until": 9e12}})
        self.assertEqual((await self.pick(form)).headers["Location"], "/choose-account")
        self.assertEqual((len(self.claims.rows), self.uids()), (1, {OLD, NEW}))
        self.users.update_one({"uid": NEW}, {"$unset": {"mal_refresh_lock_until": ""}})
        await self.pick(form)
        self.assertEqual(self.browser["user"], {"uid": OLD})

    async def test_cancel_and_account_deletion_drop_the_saved_login(self):
        await self.signin()
        page = await self.show()
        response = await self.pick({"choice": "cancel", "csrf_token": page["cancel_csrf"]})
        self.assertEqual(response.headers["Location"], "/")
        self.assertFalse(self.claims.rows)
        self.assertEqual(self.uids(), {OLD, NEW})
        await self.signin()
        account_cleanup.clear_deleted_account(self.db, OLD, [OLD])
        self.assertFalse(self.claims.rows)

    async def test_guest_account_is_removed_only_after_the_choice(self):
        self.users.insert_one({"_id": "g", "uid": "guest", "is_guest": True, "manifest_token": "g"})
        self.browser["user"] = {"uid": "guest"}
        with patch.object(helpers, "can_edit_settings", return_value=True):
            await self.signin()
        self.assertTrue((await self.show())["guest"])
        self.assertIn("guest", self.uids())
        await self.pick(await self.form(1))
        self.assertNotIn("guest", self.uids())
        self.assertEqual(self.browser["user"], {"uid": NEW})

    async def test_reconnecting_and_config_sign_in_offer_the_choice_and_a_third_account_is_refused(self):
        self.browser.update(user={"uid": OLD}, playback_auth={"uid": OLD, "provider": "mal", "identity": "27"})
        self.assertEqual((await self.signin("link"))[0]["claim_url"], "/choose-account")
        self.assertEqual(self.browser["user"], {"uid": OLD})
        self.browser.clear()
        with patch.object(helpers, "settings_target", return_value=NEW):
            self.assertEqual((await self.signin("settings"))[0]["claim_url"], "/choose-account")
        with patch.object(helpers, "settings_target", return_value="elsewhere"):
            self.assertNotIn("claim_url", (await self.signin("settings"))[0])
        self.users.insert_one({"_id": "z", "uid": "third", "mal_id": "3", "mal_access_token": "z"})
        self.db.get_collection(playback_grants.AUTHORITY).insert_one({"_id": "third", "ids": {"mal": "3"}})
        self.browser.clear()
        self.browser.update(user={"uid": "third"}, playback_auth={"uid": "third", "provider": "mal", "identity": "3"})
        payload, status = await self.signin("link")
        self.assertEqual((status, "claim_url" in payload), (409, False))

    async def test_one_account_signs_in_directly(self):
        self.users.delete_one({"uid": NEW})
        self.assertTrue((await self.signin())["ok"])
        self.assertEqual(self.browser["user"], {"uid": OLD})


if __name__ == "__main__":
    unittest.main()
