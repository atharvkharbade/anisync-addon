"""Sign-in and account checks against the users collection."""
import tests  # noqa: F401  isort: skip

import asyncio
import secrets
import time
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

from app.services.db import tokens
from app.services.db.connection import users_collection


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


class TestSettingsSaveKeepsTokenState(unittest.IsolatedAsyncioTestCase):
    async def test_save_keeps_token_rotated_mid_request(self):
        from app.routes.ui.config_form import handle_configure_form

        with _TempUser(**_near_expiry_mal(mal_token_expired=True)) as u:
            stale = u.get()  # what the form loaded at request start
            users_collection.update_one(
                {"uid": u.uid},
                {"$set": {"mal_access_token": "rotated_access", "mal_refresh_token": "rotated_refresh"},
                 "$unset": {"mal_token_expired": ""}},
            )
            await handle_configure_form(stale, {"hide_nsfw": "false"})
            self.assertEqual(stale["mal_refresh_token"], "rotated_refresh")
            self.assertEqual(stale["mal_access_token"], "rotated_access")
            self.assertNotIn("mal_token_expired", stale)
            self.assertFalse(stale["hide_nsfw"])


class TestRateLimitKey(unittest.IsolatedAsyncioTestCase):
    async def test_ids_share_bucket_but_users_do_not(self):
        from run import app
        from app.routes import utils

        utils._rate_limit_buckets.clear()
        tc = app.test_client()
        for i in range(1, 62):
            r = await tc.get(f"/rl_user_aaa/subtitles/series/kitsu:{i}:1.json")
        self.assertEqual(r.status_code, 429, "61st subtitle request for one user across different IDs should be limited")
        r = await tc.get("/rl_user_bbb/subtitles/series/kitsu:1:1.json")
        self.assertEqual(r.status_code, 200, "another user on the same IP keeps their own limit")
        utils._rate_limit_buckets.clear()


class TestProfileSyncAndSaveRace(unittest.IsolatedAsyncioTestCase):
    async def test_profile_sync_writes_only_profile_fields(self):
        from app.routes.ui.profile_sync import sync_user_profiles_task

        with _TempUser(anilist_token="al_tok", anilist_enabled=True, anilist_id="111",
                       hide_nsfw=True, mal_refresh_token="keep_me") as u:
            stale_view = u.get()
            # something else changes the doc while the sync's API call is in flight
            async def viewer(_tok):
                users_collection.update_one({"uid": u.uid}, {"$set": {"hide_nsfw": False, "mal_refresh_token": "rotated"}})
                return {"name": "NewName", "avatar": {"large": "http://img/new.png"}}

            with patch("app.api.anilist.get_viewer", AsyncMock(side_effect=viewer)):
                await sync_user_profiles_task(u.uid)
            doc = u.get()
            self.assertEqual(doc["anilist_username"], "NewName")
            self.assertEqual(doc["anilist_picture"], "http://img/new.png")
            self.assertIn("last_profile_sync", doc)
            self.assertFalse(doc["hide_nsfw"], "profile sync must not roll back other settings")
            self.assertEqual(doc["mal_refresh_token"], "rotated")
            self.assertTrue(stale_view["hide_nsfw"])

    async def test_settings_save_keeps_profile_sync_and_anilist_id(self):
        from app.routes.ui.config_form import handle_configure_form

        with _TempUser(anilist_token="t", username="x") as u:
            stale = u.get()
            users_collection.update_one({"uid": u.uid}, {"$set": {
                "anilist_id": "222", "anilist_username": "Fresh", "picture": "http://p", "last_profile_sync": _now()}})
            await handle_configure_form(stale, {"title_language": "english"})
            self.assertEqual(stale["anilist_id"], "222")
            self.assertEqual(stale["anilist_username"], "Fresh")
            self.assertEqual(stale["picture"], "http://p")
            self.assertIn("last_profile_sync", stale)
            self.assertEqual(stale["title_language"], "english")


if __name__ == "__main__":
    unittest.main()
