import tests  # noqa: F401  isort: skip

import asyncio
import unittest
from contextlib import ExitStack, nullcontext
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import httpx
import mongomock
from quart import Blueprint, Quart

from app.api import kitsu as kitsu_api
from app.routes.auth import helpers as auth_helpers
from app.routes.auth import tracker_claims, tracker_transfers
from app.routes.auth.blueprint import auth_bp
from app.services import db as root_db
from app.services import kitsu_auth
from app.services.db import db as mongo
from app.services.db import kitsu_grants, playback_grants, write_leases
from app.services.db import users as db_users
from app.services.db.connection import db


def _reset_kitsu_token():
    kitsu_auth._mem_token = kitsu_auth._mem_exp = None
    kitsu_auth._mem_service_user_id = kitsu_auth._mem_service_username = None
    try:
        kitsu_auth._get_auth_col().delete_one({"_id": "auth_token"})
    except Exception:
        pass


class TestKitsuAuthManager(unittest.IsolatedAsyncioTestCase):
    # Keep any saved service-account session and put it back after.
    @classmethod
    def setUpClass(cls):
        cls._saved_auth = list(db.get_collection("kitsu_auth").find({}))

    @classmethod
    def tearDownClass(cls):
        _reset_kitsu_token()
        collection = db.get_collection("kitsu_auth")
        collection.delete_many({})
        if cls._saved_auth:
            collection.insert_many(cls._saved_auth)

    def setUp(self):
        _reset_kitsu_token()
        kitsu_auth._mem_token = None
        kitsu_auth._mem_exp = None
        kitsu_auth._login_blocked_until = None
        db.get_collection("kitsu_auth").delete_many({})

    def tearDown(self):
        _reset_kitsu_token()
        kitsu_auth._mem_token = None
        kitsu_auth._mem_exp = None
        kitsu_auth._login_blocked_until = None
        db.get_collection("kitsu_auth").delete_many({})

    async def test_no_credentials_returns_none_and_makes_no_call(self):
        with patch("app.services.kitsu_auth.kitsu_login_enabled", return_value=False):
            client = MagicMock()
            client.post = AsyncMock()
            with patch("app.services.kitsu_auth.get_client", return_value=client):
                token = await kitsu_auth.get_kitsu_token()
                self.assertIsNone(token)
                client.post.assert_not_called()

    async def test_fresh_token_reused_with_no_http_call(self):
        # Insert a token valid for 20 days
        now = datetime.now(UTC).replace(tzinfo=None)
        db.get_collection("kitsu_auth").insert_one({
            "_id": "auth_token",
            "access_token": "valid_mock_token_123",
            "refresh_token": "mock_refresh_123",
            "expires_at": now + timedelta(days=20),
            "updated_at": now,
        })

        client = MagicMock()
        client.post = AsyncMock()
        with patch("app.services.kitsu_auth.kitsu_login_enabled", return_value=True), \
             patch("app.services.kitsu_auth.get_client", return_value=client):
            token = await kitsu_auth.get_kitsu_token()
            self.assertEqual(token, "valid_mock_token_123")
            client.post.assert_not_called()

            # Second call hits memory cache
            token2 = await kitsu_auth.get_kitsu_token()
            self.assertEqual(token2, "valid_mock_token_123")
            client.post.assert_not_called()

    async def test_expiring_soon_renews_with_refresh_token(self):
        # Token expiring in 2 days (less than 3 days threshold)
        now = datetime.now(UTC).replace(tzinfo=None)
        db.get_collection("kitsu_auth").insert_one({
            "_id": "auth_token",
            "access_token": "old_token_xyz",
            "refresh_token": "valid_refresh_token_xyz",
            "expires_at": now + timedelta(days=2),
            "updated_at": now,
        })

        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {
            "access_token": "new_renewed_token_456",
            "refresh_token": "new_refresh_token_456",
            "expires_in": 2592000,
        }
        client = MagicMock()
        client.post = AsyncMock(return_value=resp)

        with patch("app.services.kitsu_auth.kitsu_login_enabled", return_value=True), \
             patch("app.services.kitsu_auth.get_client", return_value=client):
            token = await kitsu_auth.get_kitsu_token()
            self.assertEqual(token, "new_renewed_token_456")
            client.post.assert_called_once()
            call_kwargs = client.post.call_args[1]
            self.assertEqual(call_kwargs["data"]["grant_type"], "refresh_token")
            self.assertEqual(call_kwargs["data"]["refresh_token"], "valid_refresh_token_xyz")

    async def test_refresh_token_failure_falls_back_to_password_login(self):
        now = datetime.now(UTC).replace(tzinfo=None)
        db.get_collection("kitsu_auth").insert_one({
            "_id": "auth_token",
            "access_token": "old_token_xyz",
            "refresh_token": "bad_refresh_token",
            "expires_at": now + timedelta(days=1),
            "updated_at": now,
        })

        refresh_resp = MagicMock()
        refresh_resp.status_code = 400
        refresh_resp.json.return_value = {"error": "invalid_grant"}

        password_resp = MagicMock()
        password_resp.status_code = 200
        password_resp.json.return_value = {
            "access_token": "password_login_token_789",
            "refresh_token": "new_refresh_789",
            "expires_in": 2592000,
        }

        client = MagicMock()
        client.post = AsyncMock(side_effect=[refresh_resp, password_resp])

        with patch("app.services.kitsu_auth.kitsu_login_enabled", return_value=True), \
             patch("app.services.kitsu_auth.get_client", return_value=client):
            token = await kitsu_auth.get_kitsu_token()
            self.assertEqual(token, "password_login_token_789")
            self.assertEqual(client.post.call_count, 2)
            # Second call used password grant
            self.assertEqual(client.post.call_args_list[1][1]["data"]["grant_type"], "password")

    async def test_login_failure_sets_10_minute_backoff(self):
        fail_resp = MagicMock()
        fail_resp.status_code = 401
        fail_resp.json.return_value = {"error": "invalid_grant", "error_description": "Bad credentials"}

        client = MagicMock()
        client.post = AsyncMock(return_value=fail_resp)

        with patch("app.services.kitsu_auth.kitsu_login_enabled", return_value=True), \
             patch("app.services.kitsu_auth.get_client", return_value=client):
            token1 = await kitsu_auth.get_kitsu_token()
            self.assertIsNone(token1)
            self.assertEqual(client.post.call_count, 1)

            # Subsequent call within backoff period skips HTTP call
            token2 = await kitsu_auth.get_kitsu_token()
            self.assertIsNone(token2)
            self.assertEqual(client.post.call_count, 1)

            # Verify last_failure_at recorded in Mongo
            doc = db.get_collection("kitsu_auth").find_one({"_id": "auth_token"})
            self.assertIsNotNone(doc.get("last_failure_at"))

    async def test_concurrent_calls_produce_single_renewal(self):
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {
            "access_token": "concurrent_token_111",
            "refresh_token": "refresh_111",
            "expires_in": 2592000,
        }

        async def slow_post(*args, **kwargs):
            await asyncio.sleep(0.05)
            return resp

        client = MagicMock()
        client.post = AsyncMock(side_effect=slow_post)

        with patch("app.services.kitsu_auth.kitsu_login_enabled", return_value=True), \
             patch("app.services.kitsu_auth.get_client", return_value=client):
            t1, t2 = await asyncio.gather(
                kitsu_auth.get_kitsu_token(),
                kitsu_auth.get_kitsu_token(),
            )
            self.assertEqual(t1, "concurrent_token_111")
            self.assertEqual(t2, "concurrent_token_111")
            self.assertEqual(client.post.call_count, 1)

    async def test_kitsu_authed_get_on_401_refreshes_and_retries(self):
        unauth_resp = MagicMock()
        unauth_resp.status_code = 401

        ok_resp = MagicMock()
        ok_resp.status_code = 200

        login_resp = MagicMock()
        login_resp.status_code = 200
        login_resp.json.return_value = {
            "access_token": "refreshed_auth_token_222",
            "refresh_token": "ref_222",
            "expires_in": 2592000,
        }

        client = MagicMock()
        client.get = AsyncMock(side_effect=[unauth_resp, ok_resp])
        client.post = AsyncMock(return_value=login_resp)

        now = datetime.now(UTC).replace(tzinfo=None)
        db.get_collection("kitsu_auth").insert_one({
            "_id": "auth_token",
            "access_token": "expired_or_revoked_token",
            "refresh_token": "mock_refresh",
            "expires_at": now + timedelta(days=20),
            "updated_at": now,
        })

        with patch("app.services.kitsu_auth.kitsu_login_enabled", return_value=True), \
             patch("app.services.kitsu_auth.get_client", return_value=client):
            res = await kitsu_auth.kitsu_authed_get("https://kitsu.io/api/edge/anime/50798")
            self.assertEqual(res, ok_resp)
            self.assertEqual(client.get.call_count, 2)
            # Second call used new token
            headers2 = client.get.call_args_list[1][1]["headers"]
            self.assertEqual(headers2["Authorization"], "Bearer refreshed_auth_token_222")

    async def test_logs_never_contain_password_or_token(self):
        mock_secret_token = "secret_access_token_99999"
        mock_password = "SecretPassword123!"

        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {
            "access_token": mock_secret_token,
            "refresh_token": "secret_refresh_token_88888",
            "expires_in": 2592000,
        }
        client = MagicMock()
        client.post = AsyncMock(return_value=resp)

        with self.assertLogs("anisync.auth", level="DEBUG") as log_capture:
            with patch("app.services.kitsu_auth.kitsu_login_enabled", return_value=True), \
                 patch("app.services.kitsu_auth.Config.KITSU_PASSWORD", mock_password), \
                 patch("app.services.kitsu_auth.get_client", return_value=client):
                await kitsu_auth.get_kitsu_token()

        all_logs = " ".join(log_capture.output)
        self.assertNotIn(mock_secret_token, all_logs)
        self.assertNotIn(mock_password, all_logs)
        self.assertNotIn("secret_refresh_token", all_logs)


class TestWorkerLeaseBlocks(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.col = mongo.get_collection("kitsu_auth")
        self.saved = self.col.find_one({"_id": "auth_token"})
        self.col.delete_one({"_id": "auth_token"})
        kitsu_auth._mem_token = kitsu_auth._mem_exp = kitsu_auth._login_blocked_until = None
        p = patch.object(kitsu_auth, "kitsu_login_enabled", return_value=True)
        p.start(); self.addCleanup(p.stop)

    def tearDown(self):
        self.col.delete_one({"_id": "auth_token"})
        if self.saved:
            self.col.insert_one(self.saved)
        kitsu_auth._mem_token = kitsu_auth._mem_exp = kitsu_auth._login_blocked_until = None

    async def test_other_workers_lease_is_respected(self):
        """Another worker holds the lease and finishes: this worker must reuse its token, not log in again."""
        import time
        from datetime import UTC, datetime, timedelta

        self.col.insert_one({"_id": "auth_token", "refresh_lock_until": time.time() + 15})

        async def other_worker():
            await asyncio.sleep(0.5)
            self.col.update_one({"_id": "auth_token"}, {"$set": {
                "access_token": "from_worker2", "refresh_token": "r2",
                "expires_at": datetime.now(UTC).replace(tzinfo=None) + timedelta(days=30)},
                "$unset": {"refresh_lock_until": ""}})

        client = MagicMock(); client.post = AsyncMock(side_effect=AssertionError("must not log in while another worker holds the lease"))
        with patch.object(kitsu_auth, "get_client", return_value=client):
            token, _ = await asyncio.gather(kitsu_auth.get_kitsu_token(), other_worker())
        self.assertEqual(token, "from_worker2")


def _make_auth_app() -> Quart:
    app = Quart(__name__)
    app.secret_key = "test-secret"
    ui = Blueprint("ui", __name__)
    ui.add_url_rule("/configure", endpoint="configure", view_func=lambda: "settings")
    ui.add_url_rule("/", endpoint="index", view_func=lambda: "home")
    app.register_blueprint(ui)
    app.register_blueprint(auth_bp)
    return app


class TestKitsuDeleteLease(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = mongomock.MongoClient()["anisync_a1"]
        self.users = self.db.get_collection("users")
        self.app = _make_auth_app()
        self.owner_uid = "owner_a1"
        self.other_uid = "other_a1"
        self.users.insert_one({
            "_id": self.other_uid,
            "uid": self.other_uid,
            "kitsu_user_id": "555",
            "kitsu_link_id": "link-other",
            "manifest_token": "tok-other",
        })
        self.users.insert_one({
            "_id": self.owner_uid,
            "uid": self.owner_uid,
            "anilist_id": "al-owner",
            "anilist_token": "tok-al-owner",
            "manifest_token": "tok-owner",
        })
        self.db.get_collection("kitsu_user_grants").insert_one({
            "_id": self.other_uid,
            "link_id": "link-other",
            **kitsu_grants.token_fields(kitsu_api.grant_fields({
                "access_token": "tok-kitsu-old",
                "refresh_token": "ref-old",
                "expires_in": 3600,
            })),
        })
        self.db.get_collection(playback_grants.AUTHORITY).insert_one({
            "_id": self.owner_uid,
            "ids": {"anilist": "al-owner"},
        })

    async def _post_delete_current(self, leased_targets: list, fail_for_uid: str | None = None):
        def fake_claim(key, owner=None, ttl=None):
            leased_targets.append(key)
            if fail_for_uid and key == f"link:{fail_for_uid}":
                return None
            return f"lease-{key}"

        with ExitStack() as stack:
            for mod in (root_db, db_users, auth_helpers, tracker_claims, tracker_transfers, playback_grants, kitsu_grants, write_leases):
                if hasattr(mod, "db"):
                    stack.enter_context(patch.object(mod, "db", self.db))
            for mod in (db_users, playback_grants, kitsu_grants):
                if hasattr(mod, "users_collection"):
                    stack.enter_context(patch.object(mod, "users_collection", self.users))
            stack.enter_context(patch.object(tracker_transfers, "account_lock", side_effect=lambda *a, **k: nullcontext()))
            stack.enter_context(patch.object(tracker_transfers, "claim_kitsu_lease", side_effect=fake_claim))
            stack.enter_context(patch.object(tracker_transfers, "release_kitsu_lease"))
            stack.enter_context(patch.object(kitsu_grants, "claim_kitsu_lease", side_effect=fake_claim))
            stack.enter_context(patch.object(kitsu_grants, "release_kitsu_lease"))
            stack.enter_context(patch.object(tracker_transfers, "schedule_simkl_revocation"))
            stack.enter_context(patch.object(tracker_claims, "schedule_simkl_revocation"))
            stack.enter_context(patch.object(tracker_claims, "request_push"))
            stack.enter_context(patch.object(tracker_claims, "refresh_recommendations"))
            stack.enter_context(patch.object(tracker_claims, "owning_user", return_value=self.users.find_one({"uid": self.owner_uid})))

            owner = self.users.find_one({"uid": self.owner_uid})
            other = self.users.find_one({"uid": self.other_uid})
            client = self.app.test_client()
            async with client.session_transaction() as sess:
                sess["user_id"] = self.owner_uid
                sess["playback_auth"] = {"uid": self.owner_uid, "provider": "anilist", "identity": "al-owner"}
                auth_helpers.store_tracker_claim(
                    sess,
                    auth_helpers.TrackerLinkCollision(other, owner),
                    "kitsu",
                    "555",
                    {
                        "profile": {"id": "555", "username": "kuser", "avatar": ""},
                        "fields": kitsu_api.grant_fields({
                            "access_token": "tok-kitsu-new",
                            "refresh_token": "ref-new",
                            "expires_in": 3600,
                        }),
                    },
                )
                claim_id = sess[auth_helpers.CLAIM_SESSION_KEY]
                self.claim_id = claim_id
                csrf = tracker_claims._csrf(sess, claim_id, "delete-current")
                claim = self.db.get_collection(auth_helpers.CLAIMS).find_one({"_id": claim_id})
                confirmation = tracker_claims._plan(claim, other, owner, sess)["confirmation"]

            return await client.post(
                "/tracker-account-choice",
                form={
                    "claim_id": self.claim_id,
                    "choice": "delete-current",
                    "csrf_token": csrf,
                    "confirmation": confirmation,
                },
            )

    async def test_kitsu_delete_current_claims_both_leases(self):
        leased = []
        resp = await self._post_delete_current(leased)
        self.assertEqual(resp.status_code, 303)
        self.assertIn("#install", resp.headers["Location"])
        self.assertIn(f"link:{self.owner_uid}", leased)
        self.assertIn(f"link:{self.other_uid}", leased)

    async def test_kitsu_delete_current_fails_when_other_lease_held(self):
        leased = []
        resp = await self._post_delete_current(leased, fail_for_uid=self.other_uid)
        self.assertEqual(resp.status_code, 303)
        self.assertIn("#accounts", resp.headers["Location"])
        # Transfer did not run: claim is still present and owner still exists.
        self.assertIsNotNone(self.db.get_collection(auth_helpers.CLAIMS).find_one({"_id": self.claim_id}))
        self.assertIsNotNone(self.users.find_one({"uid": self.owner_uid}))


class TestKitsuRejectedToken(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = mongomock.MongoClient()["anisync_a4"]
        kitsu_auth._mem_token = None
        kitsu_auth._mem_exp = None
        kitsu_auth._login_blocked_until = None

    def tearDown(self):
        kitsu_auth._mem_token = None
        kitsu_auth._mem_exp = None
        kitsu_auth._login_blocked_until = None

    async def test_force_refresh_skips_rejected_token_and_returns_new_token(self):
        col = self.db.get_collection("kitsu_auth")
        future = datetime.now(UTC).replace(tzinfo=None) + timedelta(days=20)
        col.insert_one({
            "_id": "auth_token",
            "access_token": "rejected-tok",
            "refresh_token": "ref-1",
            "expires_at": future,
            "refresh_lock_until": 9e12,
        })

        sleeps = 0

        async def fake_sleep(_delay):
            nonlocal sleeps
            sleeps += 1
            if sleeps == 2:
                # Another worker finishes refreshing and writes a new token mid-wait.
                col.update_one(
                    {"_id": "auth_token"},
                    {"$set": {"access_token": "fresh-tok", "expires_at": future}},
                )

        with (
            patch.object(kitsu_auth, "kitsu_login_enabled", return_value=True),
            patch.object(kitsu_auth, "_get_auth_col", return_value=col),
            patch.object(kitsu_auth.asyncio, "sleep", side_effect=fake_sleep),
            patch.object(kitsu_api, "refresh", AsyncMock()) as refresh_mock,
        ):
            token = await kitsu_auth.get_kitsu_token(force_refresh=True, rejected_token="rejected-tok")

        self.assertEqual(token, "fresh-tok")
        self.assertEqual(sleeps, 2)
        refresh_mock.assert_not_awaited()

    async def test_kitsu_authed_get_passes_rejected_token_on_401(self):
        resp_401 = httpx.Response(401, request=httpx.Request("GET", "https://kitsu.io/api/edge/anime"))
        resp_200 = httpx.Response(200, request=httpx.Request("GET", "https://kitsu.io/api/edge/anime"))
        fake_client = Mock()
        fake_client.get = AsyncMock(side_effect=[resp_401, resp_200])

        with (
            patch.object(kitsu_auth, "kitsu_login_enabled", return_value=True),
            patch.object(kitsu_auth, "get_kitsu_token", AsyncMock(side_effect=["old-tok", "new-tok"])) as get_tok,
            patch.object(kitsu_auth, "get_client", return_value=fake_client),
        ):
            resp = await kitsu_auth.kitsu_authed_get("https://kitsu.io/api/edge/anime")

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            get_tok.await_args_list[1].kwargs,
            {"force_refresh": True, "rejected_token": "old-tok"},
        )


_nuvio_snapshot_patches = []


def setUpModule():
    # Nuvio sync tests run without the saved watched-history copy (it lives in the database).
    from unittest.mock import patch as _patch

    for target, new in (
        ("app.services.nuvio_watched_push._load_snapshot", lambda *_a, **_k: None),
        ("app.services.nuvio_watched_push._save_snapshot", lambda *_a, **_k: None),
    ):
        patcher = _patch(target, new)
        patcher.start()
        _nuvio_snapshot_patches.append(patcher)


def tearDownModule():
    while _nuvio_snapshot_patches:
        _nuvio_snapshot_patches.pop().stop()
