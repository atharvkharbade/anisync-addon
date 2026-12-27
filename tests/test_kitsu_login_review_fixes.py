"""Review fixes for the Kitsu login feature."""
import tests  # noqa: F401  isort: skip

import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from app.services import kitsu_auth
from app.services.db import db


def _ok(token):
    r = MagicMock(status_code=200)
    r.json = MagicMock(return_value={"access_token": token, "refresh_token": "r_" + token, "expires_in": 2592000})
    return r


class TestWorkerLeaseBlocks(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.col = db.get_collection("kitsu_auth")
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


class TestHiddenEntryIsClassifiedForEveryone(unittest.IsolatedAsyncioTestCase):
    async def test_anonymous_404_is_checked_with_login_but_not_returned(self):
        from app.routes.meta import fetchers

        kid = "999999123"
        col = db.get_collection("kitsu_meta_cache")
        col.delete_many({"kitsu_id": kid})
        anon = MagicMock(status_code=404)
        authed = MagicMock(status_code=200)
        authed.json = MagicMock(return_value={"data": {"id": kid, "attributes": {"nsfw": True, "status": "finished"}}})
        client = MagicMock(); client.get = AsyncMock(return_value=anon)
        try:
            with patch.object(fetchers, "get_client", return_value=client), \
                 patch.object(fetchers, "kitsu_login_enabled", return_value=True), \
                 patch("app.services.kitsu_auth.kitsu_authed_get", AsyncMock(return_value=authed)):
                self.assertEqual(await fetchers.fetch_kitsu_meta(kid, allow_nsfw=False), {})
                self.assertTrue(col.find_one({"kitsu_id": kid}).get("nsfw"))
                self.assertTrue(await fetchers.fetch_kitsu_meta(kid, allow_nsfw=True))
        finally:
            col.delete_many({"kitsu_id": kid})


if __name__ == "__main__":
    unittest.main()
