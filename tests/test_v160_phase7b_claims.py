import tests  # noqa: F401  isort: skip

import unittest
from contextlib import ExitStack, nullcontext
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

from quart import Blueprint, Quart

from app.routes.auth import anilist, helpers, mal, simkl, tracker_claims, tracker_transfers
from app.routes.auth.access import PROOF
from app.routes.install_access import resolve_install
from app.services.db import playback_grants, users
from tests.phase7b_test_support import Browser, Database

X, Y = "original", "current"


class TestTrackerClaims(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = Database()
        self.users = self.db.get_collection("users")
        self.claims = self.db.get_collection(helpers.CLAIMS)
        self.transfers = self.db.get_collection(tracker_transfers.TRANSFERS)
        self.users.insert_one({
            "_id": "x", "uid": X, "mal_id": 27, "enable_catalogs": False, "catalogs": ["anisync_search"],
            "manifest_token": "original-install",
        })
        self.users.insert_one({
            "_id": "y", "uid": Y, "anilist_id": "13", "anilist_token": "y-ani", "manifest_token": "current-install",
        })
        self.db.get_collection(playback_grants.AUTHORITY).insert_one({"_id": Y, "ids": {"anilist": "13"}})
        self.browser = Browser(user={"uid": Y}, playback_auth={"uid": Y, "provider": "anilist", "identity": "13"})
        self.app = Quart(__name__)
        self.app.secret_key = "test"
        ui = Blueprint("ui", __name__)
        ui.add_url_rule("/configure", endpoint="configure", view_func=lambda: "settings")
        ui.add_url_rule("/", endpoint="index", view_func=lambda: "home")
        self.app.register_blueprint(ui)
        self.patches = ExitStack()
        self.addCleanup(self.patches.close)
        for module in (helpers, tracker_claims, tracker_transfers, playback_grants):
            self.patches.enter_context(patch.object(module, "db", self.db))
        for module in (users, playback_grants):
            self.patches.enter_context(patch.object(module, "users_collection", self.users))
        for module in (helpers, tracker_transfers, playback_grants):
            self.patches.enter_context(patch.object(module, "account_lock", side_effect=lambda *a, **k: nullcontext()))
        self.patches.enter_context(patch.object(tracker_transfers, "claim_kitsu_lease", return_value="lease"))
        self.patches.enter_context(patch.object(tracker_transfers, "release_kitsu_lease"))
        self.revoked = self.patches.enter_context(patch.object(tracker_transfers, "schedule_simkl_revocation"))
        self.patches.enter_context(patch.object(tracker_claims, "schedule_simkl_revocation"))

    async def collision(self):
        state = helpers.start_tracker_attempt(self.browser, "mal", "link", verifier="verifier")
        with (
            patch.object(mal, "session", self.browser),
            patch.object(mal.mal_api, "get_access_token", AsyncMock(return_value={
                "access_token": "fresh-access", "refresh_token": "fresh-refresh", "expires_in": 1200,
            })),
            patch.object(mal.mal_api, "get_user_details", AsyncMock(return_value={"id": 27, "name": "MAL profile"})),
        ):
            async with self.app.test_request_context(f"/callback?state={state}&code=code"):
                result = await mal.mal_callback.__wrapped__()
        return result

    async def submit(self, action, *, browser=None, csrf=None, form=None):
        browser = self.browser if browser is None else browser
        if form is None:
            claim_id = self.browser[helpers.CLAIM_SESSION_KEY]
            plan = tracker_claims.pending_tracker_claim(self.browser, self.users.find_one({"uid": Y}))
            form = {"choice": action, "claim_id": claim_id, "csrf_token": plan["csrf"][action],
                    "confirmation": plan["confirmation"]}
            if csrf is not None:
                form["csrf_token"] = csrf
        async with self.app.test_request_context("/tracker-account-choice", method="POST", form=form):
            with patch.object(tracker_claims, "session", browser):
                return await tracker_claims.tracker_account_choice.__wrapped__()

    def signin(self, provider, identity):
        browser = Browser()
        id_field, token_field = playback_grants.TRACKER_FIELDS[provider]
        with helpers.resolve_or_create_user(browser, {"intent": "signin", "target_uid": None}, provider, identity) as (uid, draft):
            draft.update({"uid": uid, id_field: identity, token_field: "reauthorized"})
        self.assertTrue(playback_grants.owns_account(self.users.find_one({"uid": uid}), browser[PROOF]))
        return uid

    async def test_collision_stores_provider_credentials_outside_session(self):
        result = await self.collision()
        self.assertEqual(result.headers["Location"], "/configure#accounts")
        claim = self.claims.find_one({"_id": self.browser[helpers.CLAIM_SESSION_KEY]})
        self.assertEqual(claim["old_uid"], X)
        self.assertEqual(claim["current_uid"], Y)
        self.assertEqual(claim["fields"]["mal_refresh_token"], "fresh-refresh")
        self.assertEqual(claim["expires_at"] - claim["created_at"], timedelta(minutes=10))
        self.assertNotIn("fresh-", str(self.browser))
        self.assertNotIn("fresh-", str(tracker_claims.pending_tracker_claim(self.browser, self.users.find_one({"uid": Y}))))

    async def test_anilist_and_simkl_capture_verified_collisions(self):
        self.users.update_one({"uid": X}, {"$set": {"anilist_id": "18", "simkl_id": "55"}})
        state = helpers.start_tracker_attempt(self.browser, "anilist", "link")
        with (
            patch.object(anilist, "session", self.browser),
            patch.object(anilist.al_api, "get_viewer", AsyncMock(return_value={"id": 18, "name": "viewer"})),
        ):
            async with self.app.test_request_context("/anilist-save", method="POST", form={"state": state, "token": "ani"}):
                payload, status = await anilist.anilist_save.__wrapped__()
        self.assertEqual((payload["claim_url"], status), ("/configure#accounts", 409))

        state = helpers.start_tracker_attempt(self.browser, "simkl", "link", version="v2", verifier="v", redirect_uri="uri")
        grant = {"simkl_access_token": "simkl_at_private", "simkl_refresh_token": "simkl_rt_private",
                 "simkl_token_version": "v2", "simkl_scope": "media:read", "simkl_refresh_expires_at": datetime.now(UTC)}
        with (
            patch.object(simkl, "session", self.browser),
            patch.object(simkl.simkl_api, "exchange_v2_code", AsyncMock(return_value={})),
            patch.object(simkl.simkl_api, "v2_token_fields", return_value=grant),
            patch.object(simkl.simkl_api, "get_user_details", AsyncMock(return_value={"account": {"id": 55}})),
        ):
            async with self.app.test_request_context(f"/simkl-callback?state={state}&code=code&iss=https%3A%2F%2Fsimkl.com"):
                result = await simkl.simkl_callback.__wrapped__()
        self.assertEqual(result.headers["Location"], "/configure#accounts")
        claim = self.claims.find_one({"_id": self.browser[helpers.CLAIM_SESSION_KEY]})
        self.assertEqual(claim["fields"]["simkl_reconnect_reason"], "read_only_scope")
        self.assertIn("simkl_refresh_expires_at", claim["fields"])

    def test_empty_ambiguous_and_revoked_proof_do_not_create_a_claim(self):
        attempt = {"intent": "link", "target_uid": Y}
        self.users.insert_one({"uid": "duplicate", "mal_id": "27"})
        for identity in ("", "27"):
            with self.assertRaises(helpers.TrackerAccountConflict), helpers.resolve_or_create_user(
                self.browser, attempt, "mal", identity,
            ):
                self.fail("a conflict should not yield a user")
        self.browser[PROOF] = {}
        with self.assertRaises(helpers.TrackerSignInRequired), helpers.resolve_or_create_user(
            self.browser, attempt, "mal", "27",
        ):
            self.fail("a revoked proof should not yield a user")
        self.assertFalse(self.claims.rows)

    async def test_wrong_button_csrf_foreign_binding_expired_and_replay(self):
        await self.collision()
        owner = self.users.find_one({"uid": Y})
        plan = tracker_claims.pending_tracker_claim(self.browser, owner)
        response = await self.submit("switch", csrf=plan["csrf"]["cancel"])
        self.assertEqual(response[1], 403)
        foreign = Browser(self.browser)
        foreign["tracker_attempt_binding"] = "foreign"
        response = await self.submit("switch", browser=foreign)
        self.assertEqual(response[1], 403)
        self.assertEqual(len(self.claims.rows), 1)

        form = {"choice": "cancel", "claim_id": plan["id"], "csrf_token": plan["csrf"]["cancel"]}
        response = await self.submit("cancel", form=form)
        self.assertEqual(response.status_code, 303)
        self.assertFalse(self.claims.rows)
        response = await self.submit("cancel", form=form)
        self.assertEqual(response[1], 403)

        await self.collision()
        plan = tracker_claims.pending_tracker_claim(self.browser, owner)
        self.claims.rows[0]["expires_at"] = datetime.now(UTC) - timedelta(seconds=1)
        self.assertIsNone(tracker_claims.pending_tracker_claim(self.browser, owner))
        await self.submit("switch", form={"choice": "switch", "claim_id": plan["id"], "csrf_token": plan["csrf"]["switch"]})
        self.assertEqual(self.browser["user"], {"uid": Y})
        self.assertEqual(len(self.claims.rows), 1)

    async def test_busy_claim_can_be_retried_and_switch_keeps_both_accounts(self):
        await self.collision()
        with patch.object(tracker_claims, "transfer_locks", side_effect=playback_grants.LinkConflict):
            await self.submit("switch")
        self.assertEqual(len(self.claims.rows), 1)
        result = await self.submit("switch")
        self.assertEqual(result.headers["Location"], "/configure#install")
        self.assertEqual(self.browser[PROOF], {"uid": X, "provider": "mal", "identity": "27"})
        self.assertEqual(self.browser.rotations, 1)
        self.assertFalse(self.users.find_one({"uid": X})["enable_catalogs"])
        self.assertIsNotNone(self.users.find_one({"uid": Y}))

    async def test_keep_refuses_recoverable_pin_and_login_enabled_playback(self):
        self.db.get_collection(playback_grants.AUTHORITY).insert_one({"_id": X, "ids": {"simkl": "58", "mal": "27"}})
        self.db.get_collection("stremio_user_grants").insert_one({"_id": X, "login_enabled": True})
        await self.collision()
        plan = tracker_claims.pending_tracker_claim(self.browser, self.users.find_one({"uid": Y}))
        self.assertEqual(plan["other_logins"], ["Simkl", "Stremio"])
        await self.submit("keep")
        self.assertIsNotNone(self.users.find_one({"uid": X}))
        self.assertFalse(self.claims.rows)

    async def test_delete_current_moves_trackers_skips_conflicts_and_cleans_app_grants(self):
        self.users.update_one({"uid": X}, {"$set": {"anilist_id": "other-anilist", "anilist_token": "private"}})
        self.users.update_one({"uid": Y}, {"$set": {
            "simkl_id": "52", "simkl_access_token": "simkl_at_move", "simkl_refresh_token": "simkl_rt_move",
            "simkl_token_version": "v2", "simkl_scope": "media:write",
        }})
        for name in ("stremio_user_grants", "nuvio_user_grants", "kitsu_user_grants"):
            self.db.get_collection(name).insert_one({"_id": Y, "link_id": "fixture"})
        await self.collision()
        plan = tracker_claims.pending_tracker_claim(self.browser, self.users.find_one({"uid": Y}))
        self.assertEqual(plan["move_labels"], ["Simkl"])
        self.assertEqual(plan["dropped"], ["AniList"])
        self.assertEqual(plan["current_connections"], ["Stremio", "Nuvio", "Kitsu"])
        await self.submit("delete-current")
        other = self.users.find_one({"uid": X})
        self.assertEqual(other["anilist_id"], "other-anilist")
        self.assertEqual(other["simkl_refresh_token"], "simkl_rt_move")
        self.assertEqual(other["simkl_scope"], "media:write")
        self.assertEqual(playback_grants.tracker_authorities(X)["simkl"], "52")
        self.assertIsNone(self.users.find_one({"manifest_token": "current-install"}))
        for name in ("stremio_user_grants", "nuvio_user_grants", "kitsu_user_grants"):
            self.assertIsNone(self.db.get_collection(name).find_one({"_id": Y}))
        self.revoked.assert_not_called()

    async def test_keep_clears_deleted_pin_and_signs_in_to_current_account(self):
        self.db.get_collection(playback_grants.AUTHORITY).insert_one({"_id": X, "ids": {"mal": "27"}})
        await self.collision()
        await self.submit("keep")
        self.assertIsNone(self.users.find_one({"uid": X}))
        self.assertEqual(playback_grants.tracker_authorities(X), {})
        self.assertEqual(playback_grants.tracker_authorities(Y)["mal"], "27")
        self.assertEqual(self.browser[PROOF]["uid"], Y)
        self.assertEqual(self.signin("mal", "27"), Y)

    async def test_keep_does_not_repoint_deleted_legacy_install_key(self):
        self.users.update_one({"uid": X}, {"$set": {"uid": "al_27"}, "$unset": {"mal_id": ""}})
        self.users.insert_one({"uid": "27", "allow_legacy_uid": True})
        state = helpers.start_tracker_attempt(self.browser, "anilist", "link")
        with (
            patch.object(anilist, "session", self.browser),
            patch.object(anilist.al_api, "get_viewer", AsyncMock(return_value={"id": 27})),
        ):
            async with self.app.test_request_context("/anilist-save", method="POST", form={"state": state, "token": "ani"}):
                _, status = await anilist.anilist_save.__wrapped__()
        self.assertEqual(status, 409)
        await self.submit("keep")
        self.assertIsNone(self.users.find_one({"uid": "al_27"}))
        with patch("app.routes.install_access.db", self.db):
            self.assertIsNone(resolve_install("al_27"))
        self.assertEqual(self.signin("anilist", "27"), Y)

    async def test_ambiguous_moved_tracker_leaves_both_accounts(self):
        self.users.insert_one({"uid": "duplicate", "anilist_id": 13})
        await self.collision()
        await self.submit("delete-current")
        self.assertIsNotNone(self.users.find_one({"uid": Y}))
        self.assertFalse(self.transfers.rows)
        self.assertEqual(self.signin("mal", "27"), X)

    async def _interrupted(self, action, module, boundary):
        await self.collision()
        original = getattr(module, boundary)

        def crash_after(*args, **kwargs):
            original(*args, **kwargs)
            raise RuntimeError("simulated interruption")

        with patch.object(module, boundary, side_effect=crash_after):
            await self.submit(action)

    async def test_signin_recovers_when_interrupted_after_fresh_tokens(self):
        await self._interrupted("delete-current", tracker_claims, "_switch_to_other")
        self.assertEqual(self.signin("mal", "27"), X)
        self.assertEqual(self.signin("anilist", "13"), Y)

    async def test_delete_current_recovers_after_preparing_transfer(self):
        await self._interrupted("delete-current", tracker_claims, "prepare_transfer")
        self.assertEqual(self.signin("anilist", "13"), X)
        self.assertIsNone(self.users.find_one({"uid": Y}))
        self.assertFalse(self.transfers.rows)

    async def test_delete_current_recovers_after_deletion_and_before_cleanup(self):
        await self._interrupted("delete-current", tracker_transfers, "_delete_loser")
        self.db.get_collection("stremio_user_grants").insert_one({
            "_id": Y, "identity": "stranded-login", "login_enabled": True,
        })
        with self.assertRaises(playback_grants.LinkConflict):
            playback_grants.bind("stremio", "stranded-login", {}, None, None)
        self.assertEqual(self.signin("anilist", "13"), X)
        self.assertFalse(self.transfers.rows)

    async def test_delete_current_recovers_after_attaching_tracker(self):
        await self._interrupted("delete-current", tracker_transfers, "_attach_tracker")
        self.assertEqual(self.signin("anilist", "13"), X)
        self.assertFalse(self.transfers.rows)

    async def test_keep_recovers_after_cleanup_before_attaching_tracker(self):
        await self._interrupted("keep", tracker_transfers, "clear_deleted_account")
        self.assertIsNone(self.users.find_one({"uid": X}))
        self.assertEqual(self.signin("mal", "27"), Y)
        self.assertFalse(self.transfers.rows)

    async def test_recovery_does_not_delete_account_with_new_playback_login(self):
        await self._interrupted("keep", tracker_claims, "prepare_transfer")
        self.db.get_collection("nuvio_user_grants").insert_one({"_id": X, "link_id": "new", "login_enabled": True})
        self.assertEqual(self.signin("mal", "27"), X)
        self.assertIsNotNone(self.users.find_one({"uid": Y}))
        self.assertFalse(self.transfers.rows)

    async def test_keep_recovers_after_attaching_tracker_before_finishing(self):
        await self._interrupted("keep", tracker_transfers, "invalidate_transfer_caches")
        self.assertEqual(self.signin("mal", "27"), Y)
        self.assertFalse(self.transfers.rows)
