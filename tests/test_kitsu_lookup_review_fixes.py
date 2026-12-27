"""Review fixes for the Kitsu mapping lookup."""
import tests  # noqa: F401  isort: skip

import asyncio
import secrets
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from app.lib.id_resolver import resolvers
from app.services.db.connection import id_cache_collection, id_fallback_misses_collection


class TestGatherWithin(unittest.IsolatedAsyncioTestCase):
    async def test_keeps_finished_results_and_lets_slow_ones_finish(self):
        finished_late = asyncio.Event()

        async def fast(v):
            return v

        async def slow():
            await asyncio.sleep(0.3)
            finished_late.set()
            return "late"

        async def boom():
            raise RuntimeError("x")

        out = await resolvers.gather_within([fast(1), fast(2), slow(), boom()], timeout=0.1)
        self.assertEqual(sorted(out), [1, 2])
        await asyncio.wait_for(finished_late.wait(), 1)  # not cancelled: its answer still gets cached


class TestHelperUsesSavedAnswers(unittest.IsolatedAsyncioTestCase):
    async def test_saved_answer_skips_http(self):
        al = str(990000000 + secrets.randbelow(9999999))
        id_cache_collection.insert_one({"kitsu_id": 9999001, "anilist_id": al})
        try:
            client = MagicMock(); client.get = AsyncMock(side_effect=AssertionError("must not call Kitsu"))
            with patch.object(resolvers, "get_client", return_value=client):
                self.assertEqual(await resolvers.kitsu_id_from_kitsu_mappings("anilist", al), "9999001")
        finally:
            id_cache_collection.delete_many({"anilist_id": al})

    async def test_miss_ttl_is_below_discovery_refresh(self):
        self.assertLess(resolvers.KITSU_MAPPING_MISS_TTL_HOURS * 3600, 12 * 3600 - 300)
        mal = str(990000000 + secrets.randbelow(9999999))
        resp = MagicMock(status_code=200); resp.json = MagicMock(return_value={"data": []})
        client = MagicMock(); client.get = AsyncMock(return_value=resp)
        try:
            with patch.object(resolvers, "get_client", return_value=client):
                self.assertIsNone(await resolvers.kitsu_id_from_kitsu_mappings("mal", mal))
            doc = id_fallback_misses_collection.find_one({"source": "kitsu_map_mal", "source_id": mal})
            hours = (doc["expires_at"] - doc.get("created_at", doc.get("updated_at", doc["expires_at"]))).total_seconds() / 3600 if doc.get("created_at") or doc.get("updated_at") else None
            self.assertIsNotNone(doc)
            if hours is not None:
                self.assertLessEqual(round(hours), 11)
        finally:
            id_fallback_misses_collection.delete_many({"source_id": mal})


class TestSimklWatchlistAttachesSimklId(unittest.IsolatedAsyncioTestCase):
    async def test_found_id_is_attached_to_simkl(self):
        from app.routes.catalog.watchlist import common

        attached = []
        with patch.object(common, "kitsu_id_from_kitsu_mappings", AsyncMock(return_value="50990")), \
             patch("app.services.db.attach_simkl_id", lambda k, s: attached.append((k, s))):
            common.schedule_watchlist_kitsu_resolution([("anilist", "208025", None, "777")])
            await asyncio.sleep(0.05)
        self.assertEqual(attached, [("50990", "777")])

    async def test_three_tuple_items_still_work(self):
        from app.routes.catalog.watchlist import common

        mock = AsyncMock(return_value=None)
        with patch.object(common, "kitsu_id_from_kitsu_mappings", mock):
            common.schedule_watchlist_kitsu_resolution([("mal", "1", None)])
            await asyncio.sleep(0.05)
        mock.assert_awaited()


if __name__ == "__main__":
    unittest.main()


class TestNsfwHiddenEntriesIgnored(unittest.IsolatedAsyncioTestCase):
    async def test_nsfw_kitsu_item_is_not_returned_or_cached(self):
        al = str(990000000 + secrets.randbelow(9999999))
        payload = {
            "data": [{"attributes": {"externalSite": "anilist/anime", "externalId": al},
                      "relationships": {"item": {"data": {"type": "anime", "id": "50798"}}}}],
            "included": [{"type": "anime", "id": "50798", "attributes": {"nsfw": True, "ageRating": "R18"}}],
        }
        resp = MagicMock(status_code=200); resp.json = MagicMock(return_value=payload)
        client = MagicMock(); client.get = AsyncMock(return_value=resp)
        try:
            with patch.object(resolvers, "kitsu_login_enabled", return_value=False), \
                 patch.object(resolvers, "get_client", return_value=client), \
                 patch.object(resolvers, "cache_ids", side_effect=AssertionError("must not cache an NSFW-hidden id")):
                self.assertIsNone(await resolvers.kitsu_id_from_kitsu_mappings("anilist", al))
            doc = id_fallback_misses_collection.find_one({"source": "kitsu_map_anilist", "source_id": al})
            self.assertIsNotNone(doc)
        finally:
            id_fallback_misses_collection.delete_many({"source_id": al})

    async def test_nsfw_kitsu_item_is_returned_and_flagged_when_login_enabled(self):
        al = str(990000000 + secrets.randbelow(9999999))
        payload = {
            "data": [{"attributes": {"externalSite": "anilist/anime", "externalId": al},
                      "relationships": {"item": {"data": {"type": "anime", "id": "50798"}}}}],
            "included": [{"type": "anime", "id": "50798", "attributes": {"nsfw": True, "ageRating": "R18"}}],
        }
        resp = MagicMock(status_code=200); resp.json = MagicMock(return_value=payload)
        client = MagicMock(); client.get = AsyncMock(return_value=resp)
        try:
            with patch.object(resolvers, "kitsu_login_enabled", return_value=True), \
                 patch.object(resolvers, "get_client", return_value=client), \
                 patch.object(resolvers, "cache_ids") as mock_cache:
                kid = await resolvers.kitsu_id_from_kitsu_mappings("anilist", al)
                self.assertEqual(kid, "50798")
                mock_cache.assert_called_once()
        finally:
            id_cache_collection.delete_many({"kitsu_id": 50798})

