import tests  # noqa: F401  isort: skip

import unittest
from contextlib import ExitStack, nullcontext
from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import mongomock
from quart import Blueprint, Quart

from app.api import kitsu as kitsu_api
from app.routes.auth import helpers, kitsu, nuvio, playback, stremio, tracker_claims, tracker_transfers
from app.routes.auth import kitsu as kitsu_route
from app.routes.auth.access import PROOF
from app.routes.auth.blueprint import auth_bp
from app.services import db as root_db
from app.services.db import kitsu_grants, playback_grants, users, write_leases
from config import Config
from tests.support.accounts import Browser, Database, matches

X, Y = "other_acc", "current_acc"


class _ReplaceableDocuments(Database):
    def get_collection(self, name):
        col = super().get_collection(name)
        if not getattr(col, "_claims_patched", False):
            orig_find = col.find
            orig_update_one = col.update_one

            def replace_one(selector, doc):
                for idx, row in enumerate(col.rows):
                    if matches(row, selector):
                        col.rows[idx] = deepcopy(doc)
                        return SimpleNamespace(matched_count=1)
                return SimpleNamespace(matched_count=0)

            def update_one(selector, updates, *, upsert=False):
                res = orig_update_one(selector, updates, upsert=upsert)
                if res.matched_count and "$unset" in updates:
                    row = next((r for r in col.rows if matches(r, selector)), None)
                    if row is not None:
                        for key in updates["$unset"]:
                            if "." in key:
                                target = row
                                parts = key.split(".")
                                for name in parts[:-1]:
                                    target = target.get(name) if isinstance(target, dict) else None
                                if isinstance(target, dict):
                                    target.pop(parts[-1], None)
                return res

            col.replace_one = replace_one
            col.update_one = update_one
            col.find = lambda selector, projection=None: orig_find(selector)
            col._claims_patched = True
        return col


class TestPlaybackAndKitsuClaims(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = _ReplaceableDocuments()
        self.users = self.db.get_collection("users")
        self.claims = self.db.get_collection(helpers.CLAIMS)
        self.transfers = self.db.get_collection(tracker_transfers.TRANSFERS)
        self.users.insert_one({"_id": "x", "uid": X, "manifest_token": "tok-x"})
        self.users.insert_one({"_id": "y", "uid": Y, "anilist_id": "al-y", "anilist_token": "tok-al-y", "manifest_token": "tok-y"})
        self.db.get_collection(playback_grants.AUTHORITY).insert_one({"_id": Y, "ids": {"anilist": "al-y"}})
        self.browser = Browser(user={"uid": Y}, playback_auth={"uid": Y, "provider": "anilist", "identity": "al-y"})

        self.app = Quart(__name__)
        self.app.secret_key = "test"
        ui = Blueprint("ui", __name__)
        ui.add_url_rule("/configure", endpoint="configure", view_func=lambda: "settings")
        ui.add_url_rule("/", endpoint="index", view_func=lambda: "home")
        self.app.register_blueprint(ui)

        self.patches = ExitStack()
        self.addCleanup(self.patches.close)
        for module in (helpers, tracker_claims, tracker_transfers, playback_grants, kitsu_grants, playback, stremio, nuvio, root_db):
            if hasattr(module, "db"):
                self.patches.enter_context(patch.object(module, "db", self.db))
        for module in (users, playback_grants, kitsu_grants):
            self.patches.enter_context(patch.object(module, "users_collection", self.users))
        for module in (helpers, tracker_transfers, playback_grants, stremio, nuvio):
            if hasattr(module, "account_lock"):
                self.patches.enter_context(patch.object(module, "account_lock", side_effect=lambda *a, **k: nullcontext()))
        for module in (tracker_transfers, kitsu_grants):
            self.patches.enter_context(patch.object(module, "claim_kitsu_lease", return_value="lease"))
            self.patches.enter_context(patch.object(module, "release_kitsu_lease"))
        self.patches.enter_context(patch.object(tracker_transfers, "schedule_simkl_revocation"))
        self.patches.enter_context(patch.object(tracker_claims, "schedule_simkl_revocation"))
        self.patches.enter_context(patch.object(tracker_claims, "request_push"))
        self.patches.enter_context(patch.object(tracker_claims, "refresh_recommendations"))
        self.patches.enter_context(patch.object(Config, "PROTOCOL", "https"))
        self.patches.enter_context(patch.object(Config, "REDIRECT_URL", "anisync.test"))

    async def _submit(self, action):
        claim_id = self.browser[helpers.CLAIM_SESSION_KEY]
        plan = tracker_claims.pending_tracker_claim(self.browser, self.users.find_one({"uid": Y}))
        form = {
            "choice": action,
            "claim_id": claim_id,
            "csrf_token": plan["csrf"][action],
            "confirmation": plan["confirmation"],
        }
        async with self.app.test_request_context("/tracker-account-choice", method="POST", form=form):
            with patch.object(tracker_claims, "session", self.browser), patch.object(playback, "session", self.browser):
                return await tracker_claims.tracker_account_choice.__wrapped__()

    async def test_kitsu_collision_allows_keep_move_and_switch(self):
        self.users.update_one({"uid": X}, {"$set": {"kitsu_user_id": "k1", "kitsu_username": "OldK", "kitsu_link_id": "kl-1"}})
        self.db.get_collection("kitsu_user_grants").insert_one({
            "_id": X, "link_id": "kl-1", "access_token": "old-k", "refresh_token": "old-rk",
            "refresh_token_sha256": "h", "revision": "r1",
        })
        headers = {"Origin": "https://anisync.test", "Host": "anisync.test"}
        with (
            patch.object(kitsu, "session", self.browser),
            patch.object(kitsu, "_allowed_attempt", return_value=True),
            patch.object(kitsu.kitsu_api, "password_login", AsyncMock(return_value={"access_token": "new-k", "refresh_token": "new-rk"})),
            patch.object(kitsu.kitsu_api, "grant_fields", side_effect=lambda d: {"access_token": d["access_token"], "refresh_token": d["refresh_token"]}),
            patch.object(kitsu.kitsu_api, "get_self", AsyncMock(return_value={"id": "k1", "username": "NewK", "avatar": ""})),
        ):
            async with self.app.test_request_context("/connect-kitsu", method="POST", headers=headers, json={"username": "u", "password": "p"}):
                payload, status, _ = await kitsu.connect_kitsu()
        self.assertEqual(status, 409)
        self.assertEqual(payload["claim_url"], "/configure#accounts")

        plan = tracker_claims.pending_tracker_claim(self.browser, self.users.find_one({"uid": Y}))
        self.assertEqual(plan["label"], "Kitsu")
        self.assertEqual(plan["other_logins"], [])

        resp = await self._submit("keep")
        self.assertEqual(resp.headers["Location"], "/configure#install")
        self.assertIsNone(self.users.find_one({"uid": X}))
        winner = self.users.find_one({"uid": Y})
        self.assertEqual(winner["kitsu_user_id"], "k1")
        self.assertEqual(winner["kitsu_username"], "NewK")
        self.assertEqual(self.db.get_collection("kitsu_user_grants").find_one({"_id": Y})["access_token"], "new-k")
        self.assertIsNone(self.db.get_collection("kitsu_user_grants").find_one({"_id": X}))

    async def test_stremio_collision_offers_switch_and_blocks_keep_when_other_has_tracker(self):
        self.users.update_one({"uid": X}, {"$set": {"mal_id": "77", "mal_access_token": "mal-tok"}})
        self.db.get_collection("stremio_user_grants").insert_one({
            "_id": X, "identity": "stremio-id-1", "link_id": "sl-1", "login_enabled": True, "auth_key": "old-key",
        })
        headers = {"Origin": "https://anisync.test", "Host": "anisync.test"}
        with (
            patch.object(stremio, "session", self.browser),
            patch.object(playback, "session", self.browser),
            patch.object(stremio, "limit_attempt", return_value=True),
            patch.object(stremio.stremio, "login", AsyncMock(return_value="fresh-key")),
            patch.object(stremio.stremio, "get_user", AsyncMock(return_value={"_id": "acc1", "email": "a@b.c"})),
            patch.object(stremio.stremio, "account_identity", return_value=("acc1", "")),
            patch.object(stremio.stremio, "profiles", return_value=[
                stremio.stremio.Profile(id="acc1", name="Master", primary=True, has_pin=False, can_manage_addons=True),
            ]),
            patch("app.services.crypto.encrypt_credential", side_effect=lambda v: f"enc:{v}"),
            patch("app.services.stremio_credentials.encrypt_credential", side_effect=lambda v: f"enc:{v}"),
        ):
            async with self.app.test_request_context("/connect-stremio", method="POST", headers=headers, json={"email": "a@b.c", "password": "pw"}):
                with patch.object(stremio, "identity_digest", return_value="stremio-id-1"):
                    payload, status, _ = await stremio.connect_stremio()
        self.assertEqual(status, 409)
        self.assertEqual(payload["claim_url"], "/configure#accounts")

        plan = tracker_claims.pending_tracker_claim(self.browser, self.users.find_one({"uid": Y}))
        self.assertEqual(plan["label"], "Stremio")
        self.assertEqual(plan["other_logins"], ["MyAnimeList"])

        resp = await self._submit("switch")
        self.assertEqual(resp.headers["Location"], "/configure#install")
        self.assertEqual(self.browser["user"]["uid"], X)
        self.assertEqual(self.browser[PROOF], {"uid": X, "provider": "stremio", "identity": "stremio-id-1"})
        self.assertEqual(self.db.get_collection("stremio_user_grants").find_one({"_id": X})["encrypted_auth_key"], "enc:fresh-key")

    async def test_nuvio_collision_keep_moves_grant_and_deletes_other(self):
        issuer = "https://nuvio.test"
        nuvio_id = playback_grants.identity_digest(issuer, "n-acc", "p1")
        self.db.get_collection("nuvio_user_grants").insert_one({
            "_id": X, "identity": nuvio_id, "link_id": "nl-1", "login_enabled": True,
        })
        headers = {"Origin": "https://anisync.test", "Host": "anisync.test"}
        self.browser["nuvio_attempt_binding"] = "nbind"
        self.db.get_collection("nuvio_signin_attempts").insert_one({
            "_id": playback_grants.identity_digest("n-attempt"), "binding": "nbind",
            "target_uid": Y, "signin_uid": None, "expires_at": datetime.now(UTC).replace(year=2099),
        })
        prof = type("P", (), {"id": "p1", "name": "Default"})()
        rot = type("R", (), {"refresh_token": "rot-rt"})()
        with (
            patch.object(nuvio, "session", self.browser),
            patch.object(playback, "session", self.browser),
            patch.object(nuvio, "limit_attempt", return_value=True),
            patch.object(nuvio.nuvio, "browser_config", return_value={"base": issuer, "key": "k"}),
            patch.object(nuvio.nuvio, "uuid", side_effect=lambda x: x),
            patch.object(nuvio.nuvio, "get_user", AsyncMock(return_value={"id": "n-acc", "email": "n@test"})),
            patch.object(nuvio.nuvio, "profiles", AsyncMock(return_value=[prof])),
            patch.object(nuvio.nuvio, "select_profile", return_value=prof),
            patch.object(nuvio.nuvio, "handoff", AsyncMock(return_value=(rot, "sess-1"))),
            patch.object(nuvio, "encrypt_credential", side_effect=lambda v: f"enc:{v}"),
        ):
            async with self.app.test_request_context("/connect-nuvio", method="POST", headers=headers, json={
                "profile_id": "p1", "profile_index": 1, "access_token": "acc", "refresh_token": "ref", "attempt": "n-attempt",
            }):
                payload, status, _ = await nuvio.connect_nuvio()
        self.assertEqual(status, 409)
        self.assertEqual(payload["claim_url"], "/configure#accounts")

        resp = await self._submit("keep")
        self.assertEqual(resp.headers["Location"], "/configure#install")
        self.assertIsNone(self.users.find_one({"uid": X}))
        self.assertIsNone(self.db.get_collection("nuvio_user_grants").find_one({"_id": X}))
        moved = self.db.get_collection("nuvio_user_grants").find_one({"_id": Y})
        self.assertEqual(moved["identity"], nuvio_id)
        self.assertEqual(moved["refresh_token"], "enc:rot-rt")

    async def test_stremio_move_keeps_other_account_and_revokes_nothing(self):
        self.users.update_one({"uid": X}, {"$set": {
            "mal_id": "77", "mal_access_token": "mal-tok",
            "simkl_id": "55", "simkl_access_token": "s-at", "simkl_refresh_token": "x-simkl-rt",
        }})
        self.db.get_collection("stremio_user_grants").insert_one({
            "_id": X, "identity": "stremio-id-1", "link_id": "sl-1", "login_enabled": True, "auth_key": "old-key",
        })
        self.db.get_collection("watched_push_state").insert_one({"_id": f"stremio:{X}", "link_id": "sl-1"})
        headers = {"Origin": "https://anisync.test", "Host": "anisync.test"}
        with (
            patch.object(stremio, "session", self.browser),
            patch.object(playback, "session", self.browser),
            patch.object(stremio, "limit_attempt", return_value=True),
            patch.object(stremio.stremio, "login", AsyncMock(return_value="fresh-key")),
            patch.object(stremio.stremio, "get_user", AsyncMock(return_value={"_id": "acc1", "email": "a@b.c"})),
            patch.object(stremio.stremio, "account_identity", return_value=("acc1", "")),
            patch.object(stremio.stremio, "profiles", return_value=[
                stremio.stremio.Profile(id="acc1", name="Master", primary=True, has_pin=False, can_manage_addons=True),
            ]),
            patch("app.services.crypto.encrypt_credential", side_effect=lambda v: f"enc:{v}"),
            patch("app.services.stremio_credentials.encrypt_credential", side_effect=lambda v: f"enc:{v}"),
        ):
            async with self.app.test_request_context("/connect-stremio", method="POST", headers=headers, json={"email": "a@b.c", "password": "pw"}):
                with patch.object(stremio, "identity_digest", return_value="stremio-id-1"):
                    _, status, _ = await stremio.connect_stremio()
        self.assertEqual(status, 409)

        plan = tracker_claims.pending_tracker_claim(self.browser, self.users.find_one({"uid": Y}))
        self.assertTrue(plan["can_move"])
        resp = await self._submit("move")
        self.assertEqual(resp.headers["Location"], "/configure#accounts")
        self.assertEqual(self.browser["user"]["uid"], Y)
        other = self.users.find_one({"uid": X})
        self.assertEqual(other["mal_access_token"], "mal-tok")
        self.assertEqual(other["simkl_refresh_token"], "x-simkl-rt")
        self.assertIsNone(self.db.get_collection("stremio_user_grants").find_one({"_id": X}))
        self.assertIsNone(self.db.get_collection("watched_push_state").find_one({"_id": f"stremio:{X}"}))
        moved = self.db.get_collection("stremio_user_grants").find_one({"_id": Y})
        self.assertEqual(moved["encrypted_auth_key"], "enc:fresh-key")
        self.assertNotIn("auth_key", moved)
        tracker_transfers.schedule_simkl_revocation.assert_not_called()

    async def test_kitsu_move_keeps_other_account_with_remaining_login(self):
        self.users.update_one({"uid": X}, {"$set": {
            "anilist_id": "al-x", "anilist_token": "tok-al-x",
            "kitsu_user_id": "k1", "kitsu_username": "OldK", "kitsu_avatar": "kav", "kitsu_link_id": "kl-1",
            "picture": "kav", "anilist_picture": "al-pic",
        }})
        self.db.get_collection("kitsu_user_grants").insert_one({
            "_id": X, "link_id": "kl-1", "access_token": "old-k", "refresh_token": "old-rk",
            "refresh_token_sha256": "h", "revision": "r1",
        })
        headers = {"Origin": "https://anisync.test", "Host": "anisync.test"}
        with (
            patch.object(kitsu, "session", self.browser),
            patch.object(kitsu, "_allowed_attempt", return_value=True),
            patch.object(kitsu.kitsu_api, "password_login", AsyncMock(return_value={"access_token": "new-k", "refresh_token": "new-rk"})),
            patch.object(kitsu.kitsu_api, "grant_fields", side_effect=lambda d: {"access_token": d["access_token"], "refresh_token": d["refresh_token"]}),
            patch.object(kitsu.kitsu_api, "get_self", AsyncMock(return_value={"id": "k1", "username": "NewK", "avatar": ""})),
        ):
            async with self.app.test_request_context("/connect-kitsu", method="POST", headers=headers, json={"username": "u", "password": "p"}):
                _, status, _ = await kitsu.connect_kitsu()
        self.assertEqual(status, 409)

        plan = tracker_claims.pending_tracker_claim(self.browser, self.users.find_one({"uid": Y}))
        self.assertTrue(plan["can_move"])
        resp = await self._submit("move")
        self.assertEqual(resp.headers["Location"], "/configure#accounts")
        other = self.users.find_one({"uid": X})
        self.assertEqual(other["anilist_token"], "tok-al-x")
        self.assertEqual(other["picture"], "al-pic")
        self.assertNotIn("kitsu_user_id", other)
        self.assertIsNone(self.db.get_collection("kitsu_user_grants").find_one({"_id": X}))
        self.assertEqual(self.users.find_one({"uid": Y})["kitsu_user_id"], "k1")
        self.assertEqual(self.db.get_collection("kitsu_user_grants").find_one({"_id": Y})["access_token"], "new-k")

    async def test_simkl_move_keeps_other_account_and_clears_old_authority_pin(self):
        self.users.update_one({"uid": X}, {"$set": {
            "mal_id": "77", "mal_access_token": "mal-tok",
            "simkl_id": "55", "simkl_access_token": "old-s-at", "simkl_refresh_token": "old-s-rt",
        }})
        self.db.get_collection(playback_grants.AUTHORITY).insert_one({"_id": X, "ids": {"mal": "77", "simkl": "55"}})
        helpers.store_tracker_claim(
            self.browser,
            helpers.TrackerLinkCollision(self.users.find_one({"uid": X}), self.users.find_one({"uid": Y})),
            "simkl", "55", {"simkl_id": "55", "simkl_access_token": "new-s-at", "simkl_refresh_token": "new-s-rt"},
        )
        plan = tracker_claims.pending_tracker_claim(self.browser, self.users.find_one({"uid": Y}))
        self.assertTrue(plan["can_move"])
        resp = await self._submit("move")
        self.assertEqual(resp.headers["Location"], "/configure#accounts")
        other = self.users.find_one({"uid": X})
        self.assertEqual(other["mal_id"], "77")
        self.assertNotIn("simkl_id", other)
        self.assertEqual(playback_grants.tracker_authorities(X), {"mal": "77"})
        winner = self.users.find_one({"uid": Y})
        self.assertEqual(winner["simkl_access_token"], "new-s-at")
        self.assertEqual(playback_grants.tracker_authorities(Y)["simkl"], "55")
        signin_browser = Browser()
        with helpers.resolve_or_create_user(signin_browser, {"intent": "signin", "target_uid": None}, "simkl", "55") as (uid, _):
            self.assertEqual(uid, Y)

    async def test_move_blocked_for_prefixed_legacy_uid_and_crash_recovers(self):
        self.users.update_one({"uid": X}, {"$set": {
            "uid": "al_18", "mal_id": "77", "mal_access_token": "mal-tok", "anilist_id": "18", "anilist_token": "old-al",
        }})
        helpers.store_tracker_claim(
            self.browser,
            helpers.TrackerLinkCollision(self.users.find_one({"uid": "al_18"}), self.users.find_one({"uid": Y})),
            "anilist", "18", {"anilist_id": "18", "anilist_token": "new-al"},
        )
        plan = tracker_claims.pending_tracker_claim(self.browser, self.users.find_one({"uid": Y}))
        self.assertFalse(plan["can_move"])
        await self._submit("move")
        self.assertEqual(self.users.find_one({"uid": Y})["anilist_id"], "al-y")
        self.assertEqual(self.users.find_one({"uid": "al_18"})["anilist_id"], "18")

        self.users.update_one({"uid": "al_18"}, {"$set": {"uid": X}})
        self.db.get_collection("nuvio_user_grants").insert_one({
            "_id": X, "identity": "nuv-1", "link_id": "nl-move", "login_enabled": True,
        })
        helpers.store_tracker_claim(
            self.browser,
            helpers.TrackerLinkCollision(self.users.find_one({"uid": X}), self.users.find_one({"uid": Y})),
            "nuvio", "nuv-1", {"refresh_token": "enc:fresh-rt"},
        )
        orig_detach = tracker_transfers._detach_playback

        def crash_after_detach(*args, **kwargs):
            orig_detach(*args, **kwargs)
            raise RuntimeError("simulated crash")

        with patch.object(tracker_transfers, "_detach_playback", side_effect=crash_after_detach):
            await self._submit("move")
        self.assertEqual(len(self.transfers.rows), 1)
        self.assertIsNone(self.db.get_collection("nuvio_user_grants").find_one({"_id": X}))
        with tracker_transfers.tracker_signin_lock(tracker_transfers.tracker_identity_key("nuvio", "nuv-1"), lambda k: nullcontext()):
            pass
        self.assertFalse(self.transfers.rows)
        self.assertEqual(self.db.get_collection("nuvio_user_grants").find_one({"_id": Y})["refresh_token"], "enc:fresh-rt")
        self.assertEqual(self.users.find_one({"uid": X})["mal_id"], "77")


def _make_auth_app() -> Quart:
    app = Quart(__name__)
    app.secret_key = "test-secret"
    ui = Blueprint("ui", __name__)
    ui.add_url_rule("/configure", endpoint="configure", view_func=lambda: "settings")
    ui.add_url_rule("/", endpoint="index", view_func=lambda: "home")
    app.register_blueprint(ui)
    app.register_blueprint(auth_bp)
    return app


class TestKitsuIdentityLock(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = mongomock.MongoClient()["anisync_a2"]
        self.users = self.db.get_collection("users")
        self.app = _make_auth_app()
        self.uid = "user_a2"
        self.users.insert_one({"_id": self.uid, "uid": self.uid, "manifest_token": "tok-a2"})
        self.origin = f"{Config.PROTOCOL}://{Config.REDIRECT_URL}"

    async def test_connect_and_signin_kitsu_conflict_when_transfer_holds_identity_lock(self):
        kitsu_id = "777"
        lock_key = tracker_transfers.tracker_identity_key("kitsu", kitsu_id)

        with ExitStack() as stack:
            for mod in (root_db, playback_grants, kitsu_grants, write_leases):
                if hasattr(mod, "db"):
                    stack.enter_context(patch.object(mod, "db", self.db))
            for mod in (playback_grants, kitsu_grants):
                if hasattr(mod, "users_collection"):
                    stack.enter_context(patch.object(mod, "users_collection", self.users))
            stack.enter_context(patch.object(
                kitsu_api,
                "password_login",
                AsyncMock(return_value={"access_token": "tok", "refresh_token": "ref", "expires_in": 3600}),
            ))
            stack.enter_context(patch.object(kitsu_api, "get_self", AsyncMock(return_value={"id": kitsu_id, "username": "kuser"})))
            stack.enter_context(patch.object(kitsu_route, "_session_user", return_value=self.users.find_one({"uid": self.uid})))

            # Hold the exact Kitsu identity lock used by transfers.
            with playback_grants.account_lock(lock_key):
                client = self.app.test_client()
                resp_connect = await client.post(
                    "/connect-kitsu",
                    json={"username": "u@example.com", "password": "secret-password"},
                    headers={"Host": Config.REDIRECT_URL, "Origin": self.origin},
                )
                self.assertEqual(resp_connect.status_code, 409)

                resp_signin = await client.post(
                    "/signin-kitsu",
                    json={"username": "u@example.com", "password": "secret-password"},
                    headers={"Host": Config.REDIRECT_URL, "Origin": self.origin},
                )
                self.assertEqual(resp_signin.status_code, 409)
