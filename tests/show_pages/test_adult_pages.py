import tests  # noqa: F401  isort: skip

import asyncio
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

from app.routes.meta import fetchers
from app.services.db import db as mongo
from app.services.db.connection import db

# Touch only this file's own rows.
TEST_IDS = {"kitsu_id": {"$in": ["123", "50798", "9999"]}}


class TestKitsuMetaNsfw(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        db.get_collection("kitsu_meta_cache").delete_many(TEST_IDS)
        fetchers._inflight.clear()

    def tearDown(self):
        db.get_collection("kitsu_meta_cache").delete_many(TEST_IDS)
        fetchers._inflight.clear()

    async def test_anonymous_200_never_uses_token(self):
        resp_anon = MagicMock()
        resp_anon.status_code = 200
        resp_anon.json.return_value = {
            "data": {
                "id": "123",
                "type": "anime",
                "attributes": {"canonicalTitle": "Safe Anime", "nsfw": False, "status": "finished"}
            }
        }
        client = MagicMock()
        client.get = AsyncMock(return_value=resp_anon)

        with patch("app.routes.meta.fetchers.get_client", return_value=client), \
             patch("app.routes.meta.fetchers.kitsu_login_enabled", return_value=True), \
             patch("app.services.kitsu_auth.kitsu_authed_get") as mock_authed:
            data = await fetchers.fetch_kitsu_meta("123", allow_nsfw=True)
            self.assertEqual(data.get("data", {}).get("id"), "123")
            mock_authed.assert_not_called()

    async def test_anonymous_404_with_allow_nsfw_uses_token_and_caches_nsfw(self):
        resp_anon = MagicMock()
        resp_anon.status_code = 404

        resp_authed = MagicMock()
        resp_authed.status_code = 200
        resp_authed.json.return_value = {
            "data": {
                "id": "50798",
                "type": "anime",
                "attributes": {"canonicalTitle": "KAMUI", "nsfw": True, "status": "finished"}
            }
        }
        client = MagicMock()
        client.get = AsyncMock(return_value=resp_anon)

        with patch("app.routes.meta.fetchers.get_client", return_value=client), \
             patch("app.routes.meta.fetchers.kitsu_login_enabled", return_value=True), \
             patch("app.services.kitsu_auth.kitsu_authed_get", AsyncMock(return_value=resp_authed)) as mock_authed:
            data = await fetchers.fetch_kitsu_meta("50798", allow_nsfw=True)
            self.assertEqual(data.get("data", {}).get("id"), "50798")
            mock_authed.assert_called_once()

            # Check cached doc in Mongo has nsfw: True
            cached = db.get_collection("kitsu_meta_cache").find_one({"kitsu_id": "50798"})
            self.assertIsNotNone(cached)
            self.assertTrue(cached.get("nsfw"))

    async def test_cached_nsfw_returns_empty_when_allow_nsfw_false(self):
        now = datetime.now(UTC).replace(tzinfo=None)
        db.get_collection("kitsu_meta_cache").insert_one({
            "kitsu_id": "50798",
            "nsfw": True,
            "data": {
                "data": {
                    "id": "50798",
                    "type": "anime",
                    "attributes": {"canonicalTitle": "KAMUI", "nsfw": True}
                }
            },
            "expires_at": now + timedelta(days=5),
            "purge_at": now + timedelta(days=35),
            "updated_at": now,
        })

        client = MagicMock()
        client.get = AsyncMock()

        with patch("app.routes.meta.fetchers.get_client", return_value=client):
            # allow_nsfw=False -> must return {} without HTTP call
            data = await fetchers.fetch_kitsu_meta("50798", allow_nsfw=False)
            self.assertEqual(data, {})
            client.get.assert_not_called()

            # allow_nsfw=True -> returns data
            data_allowed = await fetchers.fetch_kitsu_meta("50798", allow_nsfw=True)
            self.assertEqual(data_allowed.get("data", {}).get("id"), "50798")

    async def test_anonymous_and_logged_in_dont_share_inflight_task(self):
        # We start an anonymous fetch and an allow_nsfw fetch concurrently
        anon_event = asyncio.Event()
        nsfw_event = asyncio.Event()

        resp_anon = MagicMock()
        resp_anon.status_code = 404

        resp_authed = MagicMock()
        resp_authed.status_code = 200
        resp_authed.json.return_value = {
            "data": {"id": "9999", "attributes": {"nsfw": True}}
        }

        async def slow_anon_get(*args, **kwargs):
            anon_event.set()
            await asyncio.sleep(0.05)
            return resp_anon

        client = MagicMock()
        client.get = AsyncMock(side_effect=slow_anon_get)

        with patch("app.routes.meta.fetchers.get_client", return_value=client), \
             patch("app.routes.meta.fetchers.kitsu_login_enabled", return_value=True), \
             patch("app.services.kitsu_auth.kitsu_authed_get", AsyncMock(return_value=resp_authed)):
            # Both calls fired concurrently
            task_anon = asyncio.create_task(fetchers.fetch_kitsu_meta("9999", allow_nsfw=False))
            task_nsfw = asyncio.create_task(fetchers.fetch_kitsu_meta("9999", allow_nsfw=True))

            res_anon, res_nsfw = await asyncio.gather(task_anon, task_nsfw)
            # The anonymous caller must get empty dict (since it got 404 and allow_nsfw=False)
            self.assertEqual(res_anon, {})
            # The allow_nsfw caller must get the authed data
            self.assertEqual(res_nsfw.get("data", {}).get("id"), "9999")


class TestHiddenEntryIsClassifiedForEveryone(unittest.IsolatedAsyncioTestCase):
    async def test_anonymous_404_is_checked_with_login_but_not_returned(self):
        from app.routes.meta import fetchers

        kid = "999999123"
        col = mongo.get_collection("kitsu_meta_cache")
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
