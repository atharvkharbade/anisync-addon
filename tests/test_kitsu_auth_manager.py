import tests  # noqa: F401  isort: skip

import asyncio
from datetime import UTC, datetime, timedelta
import logging
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from app.services import kitsu_auth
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


if __name__ == "__main__":
    unittest.main()
