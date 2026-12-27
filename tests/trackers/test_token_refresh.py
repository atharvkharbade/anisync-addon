import tests  # noqa: F401  isort: skip

import asyncio
import secrets
import time
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock, patch

import httpx

from app.api import mal
from app.services.db import tokens
from app.services.db.connection import users_collection
from app.services.db.tokens import get_or_refresh_mal_token


class TestTokensConcurrency(unittest.IsolatedAsyncioTestCase):
    async def test_concurrent_mal_refresh_single_execution(self):
        """Simultaneous calls with manifest token and canonical uid lock on canonical uid and refresh only once."""
        user = {
            "uid": "canonical_mal_123",
            "manifest_token": "manifest_tok_abc",
            "mal_access_token": "old_access_token",
            "mal_refresh_token": "single_use_refresh_token",
            "mal_expires_at": datetime.now(UTC).replace(tzinfo=None) + timedelta(minutes=30),  # near expiry (< 2 hours)
            "mal_enabled": True,
        }

        mock_refresh_token = AsyncMock(
            return_value={
                "access_token": "new_refreshed_access_token",
                "refresh_token": "new_refreshed_refresh_token",
                "expires_in": 3600 * 24 * 30,
            }
        )

        def mock_get_user(u_id):
            if u_id in ("canonical_mal_123", "manifest_tok_abc"):
                return dict(user)
            return None

        def mock_update_user_fields(u_id, set_fields=None, unset_fields=None, expected=None):
            if set_fields:
                user.update(set_fields)
            if unset_fields:
                for f in unset_fields:
                    user.pop(f, None)
            return True

        with (
            patch("app.services.db.tokens.get_user", side_effect=mock_get_user),
            patch("app.services.db.tokens.update_user_fields", side_effect=mock_update_user_fields),
            patch("app.api.mal.refresh_token", mock_refresh_token),
        ):
            # Fire both concurrently: one with manifest token, one with canonical uid
            res1, res2 = await asyncio.gather(
                get_or_refresh_mal_token("manifest_tok_abc"),
                get_or_refresh_mal_token("canonical_mal_123"),
            )

            # Both callers must receive the new refreshed access token
            self.assertEqual(res1, "new_refreshed_access_token")
            self.assertEqual(res2, "new_refreshed_access_token")

            # Upstream refresh must be invoked EXACTLY once
            self.assertEqual(mock_refresh_token.await_count, 1)


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


class _TempUser:
    def __init__(self, **fields):
        self.uid = "zz_review_" + secrets.token_hex(6)
        self.doc = {"uid": self.uid, "manifest_token": secrets.token_urlsafe(16), **fields}

    def __enter__(self):
        users_collection.insert_one(dict(self.doc))
        return self

    def __exit__(self, *exc):
        users_collection.delete_many({"uid": self.uid})

    def get(self):
        return users_collection.find_one({"uid": self.uid})


def _near_expiry_mal(**extra):
    return {
        "mal_access_token": "old_access",
        "mal_refresh_token": "old_refresh",
        "mal_expires_at": _now() + timedelta(minutes=30),
        "mal_enabled": True,
        **extra,
    }


class TestMalRefreshAcrossWorkers(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tokens._mal_refresh_locks.clear()

    async def test_single_refresh_and_lease_released(self):
        with _TempUser(**_near_expiry_mal()) as u:
            refresh = AsyncMock(return_value={"access_token": "new_access", "refresh_token": "new_refresh", "expires_in": 86400})
            with patch("app.api.mal.refresh_token", refresh):
                a, b = await asyncio.gather(
                    tokens.get_or_refresh_mal_token(u.doc["manifest_token"]),
                    tokens.get_or_refresh_mal_token(u.uid),
                )
            self.assertEqual((a, b), ("new_access", "new_access"))
            self.assertEqual(refresh.await_count, 1)
            doc = u.get()
            self.assertEqual(doc["mal_refresh_token"], "new_refresh")
            self.assertNotIn("mal_refresh_lock_until", doc)

    async def test_other_worker_holding_lease_is_waited_for_not_duplicated(self):
        """Simulates a second uvicorn worker mid-refresh: this worker must not spend the same refresh token."""
        with _TempUser(**_near_expiry_mal(mal_refresh_lock_until=time.time() + 30)) as u:
            refresh = AsyncMock(side_effect=AssertionError("must not refresh while another worker holds the lease"))

            async def other_worker_finishes():
                await asyncio.sleep(0.6)
                users_collection.update_one(
                    {"uid": u.uid},
                    {"$set": {"mal_access_token": "worker2_access", "mal_refresh_token": "worker2_refresh",
                              "mal_expires_at": _now() + timedelta(days=30)},
                     "$unset": {"mal_refresh_lock_until": ""}},
                )

            with patch("app.api.mal.refresh_token", refresh):
                token, _ = await asyncio.gather(tokens.get_or_refresh_mal_token(u.uid), other_worker_finishes())
            self.assertEqual(token, "worker2_access")
            refresh.assert_not_awaited()
            self.assertFalse(u.get().get("mal_token_expired"))

    async def test_stale_lease_is_taken_over(self):
        with _TempUser(**_near_expiry_mal(mal_refresh_lock_until=time.time() - 5)) as u:
            refresh = AsyncMock(return_value={"access_token": "new_access", "refresh_token": "new_refresh", "expires_in": 86400})
            with patch("app.api.mal.refresh_token", refresh):
                self.assertEqual(await tokens.get_or_refresh_mal_token(u.uid), "new_access")
            self.assertEqual(refresh.await_count, 1)

    async def test_failed_refresh_after_another_worker_rotated_does_not_disconnect(self):
        with _TempUser(**_near_expiry_mal()) as u:
            async def refresh_fails_after_rotation(_old):
                users_collection.update_one(
                    {"uid": u.uid},
                    {"$set": {"mal_access_token": "rotated_access", "mal_refresh_token": "rotated_refresh",
                              "mal_expires_at": _now() + timedelta(days=30)}},
                )
                raise RuntimeError("invalid_grant")

            with patch("app.api.mal.refresh_token", AsyncMock(side_effect=refresh_fails_after_rotation)):
                self.assertEqual(await tokens.get_or_refresh_mal_token(u.uid), "rotated_access")
            doc = u.get()
            self.assertFalse(doc.get("mal_token_expired"))
            self.assertTrue(doc.get("mal_enabled"))

    async def test_genuine_refresh_failure_still_marks_expired(self):
        with _TempUser(**_near_expiry_mal()) as u:
            from app.api.mal import MalTokenInvalidError

            with patch("app.api.mal.refresh_token", AsyncMock(side_effect=MalTokenInvalidError("invalid_grant"))):
                self.assertIsNone(await tokens.get_or_refresh_mal_token(u.uid))
            doc = u.get()
            self.assertTrue(doc.get("mal_token_expired"))
            self.assertFalse(doc.get("mal_enabled"))
            self.assertNotIn("mal_refresh_lock_until", doc)

    async def test_temporary_refresh_failure_keeps_the_grant(self):
        with _TempUser(**_near_expiry_mal()) as u:
            with patch("app.api.mal.refresh_token", AsyncMock(side_effect=RuntimeError("timeout"))):
                await tokens.get_or_refresh_mal_token(u.uid)
            doc = u.get()
            self.assertFalse(doc.get("mal_token_expired"))
            self.assertNotEqual(doc.get("mal_enabled"), False)

    async def test_fresh_token_is_returned_without_lease(self):
        with _TempUser(mal_access_token="ok", mal_refresh_token="r", mal_expires_at=_now() + timedelta(days=10)) as u:
            with patch("app.api.mal.refresh_token", AsyncMock(side_effect=AssertionError)):
                self.assertEqual(await tokens.get_or_refresh_mal_token(u.uid), "ok")
            self.assertNotIn("mal_refresh_lock_until", u.get())


class TestMalRefreshOnce(unittest.IsolatedAsyncioTestCase):
    @patch("app.services.db.tokens.get_user")
    @patch("app.services.db.tokens._acquire_refresh_lease")
    @patch("app.services.db.tokens._release_refresh_lease")
    @patch("app.services.db.tokens.update_user_fields")
    @patch("app.api.mal.refresh_token", new_callable=AsyncMock)
    async def test_get_or_refresh_mal_token_force(
        self, mock_refresh_token, mock_update_user, mock_release_lease, mock_acquire_lease, mock_get_user
    ):
        now = datetime.now(UTC).replace(tzinfo=None)
        # Token is fresh (expires in 10 days)
        user = {
            "uid": "user123",
            "mal_access_token": "old_access",
            "mal_refresh_token": "old_refresh",
            "mal_expires_at": now + timedelta(days=10),
        }
        mock_get_user.return_value = user
        mock_acquire_lease.return_value = "owner"
        mock_refresh_token.return_value = {
            "access_token": "new_access",
            "refresh_token": "new_refresh",
            "expires_in": 2592000,
        }

        # With force=False, returns existing token without refreshing
        res_no_force = await get_or_refresh_mal_token("user123", force=False)
        self.assertEqual(res_no_force, "old_access")
        mock_refresh_token.assert_not_called()

        # With force=True, forces refresh via lease
        res_force = await get_or_refresh_mal_token("user123", force=True)
        self.assertEqual(res_force, "new_access")
        mock_refresh_token.assert_called_once_with("old_refresh")
        mock_acquire_lease.assert_called_once_with("user123", "mal")
        mock_release_lease.assert_called_once_with("user123", "mal", "owner")
        mock_update_user.assert_called_once()


class TestRefreshLease(unittest.IsolatedAsyncioTestCase):
    def test_release_filters_by_owner_and_unsets_both_fields(self):
        with patch.object(tokens, "users_collection") as users:
            users.update_one.return_value.matched_count = 1
            owner = tokens._acquire_refresh_lease("uid", "simkl")
            self.assertIsNotNone(owner)
            self.assertEqual(users.update_one.call_args.args[1]["$set"]["simkl_refresh_lock_owner"], owner)
            tokens._release_refresh_lease("uid", "simkl", owner)
            users.update_one.assert_called_with(
                {"uid": "uid", "simkl_refresh_lock_owner": owner},
                {"$unset": {"simkl_refresh_lock_until": "", "simkl_refresh_lock_owner": ""}},
            )

    async def test_wait_accepts_simkl_access_token_change(self):
        current = {"simkl_access_token": "rotated", "simkl_refresh_token": "stable"}
        with patch.object(tokens, "get_user", return_value=current):
            result = await tokens._wait_for_other_refresh(
                "uid",
                "simkl",
                lambda doc: doc.get("simkl_access_token") != "old",
                lambda doc: doc and doc.get("simkl_access_token"),
            )
        self.assertEqual(result, "rotated")


def _response(status, body=None):
    return httpx.Response(status, json=body or {}, request=httpx.Request("POST", "https://mal.example"))


class MalSingleUseRetry(unittest.IsolatedAsyncioTestCase):
    async def _run(self, effects, **kwargs):
        client = Mock(request=AsyncMock(side_effect=effects))
        with patch.object(mal, "get_client", return_value=client), patch.object(mal.asyncio, "sleep", AsyncMock()):
            try:
                return await mal._request("POST", "https://mal.example", **kwargs), client.request.await_count
            except Exception as error:
                return error, client.request.await_count

    async def test_refresh_is_not_resent_after_read_error(self):
        result, calls = await self._run([httpx.ReadTimeout("slow"), _response(200, {"ok": 1})], single_use=True)
        self.assertIsInstance(result, httpx.ReadTimeout)
        self.assertEqual(calls, 1)

    async def test_refresh_is_not_resent_after_server_error(self):
        result, calls = await self._run([_response(502), _response(200, {"ok": 1})], single_use=True)
        self.assertIsInstance(result, Exception)
        self.assertEqual(calls, 1)

    async def test_refresh_retries_when_never_sent(self):
        result, calls = await self._run([httpx.ConnectError("down"), _response(429), _response(200, {"ok": 1})], single_use=True)
        self.assertEqual(result, {"ok": 1})
        self.assertEqual(calls, 3)

    async def test_reads_still_retry_server_errors(self):
        result, calls = await self._run([httpx.ReadTimeout("slow"), _response(503), _response(200, {"ok": 1})])
        self.assertEqual(result, {"ok": 1})
        self.assertEqual(calls, 3)
