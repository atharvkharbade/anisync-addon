import tests  # noqa: F401  isort: skip

import asyncio
import secrets
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from app.lib.id_resolver import resolvers
from app.lib.id_resolver.resolvers import kitsu_id_from_kitsu_mappings, resolve_anilist_to_kitsu, resolve_mal_to_kitsu
from app.services.db.connection import id_cache_collection, id_fallback_misses_collection


class TestKitsuMappingHelper(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # These tests exercise the HTTP path; ignore answers already saved in the real id_cache.
        for name in ("get_cached_ids_by_anilist", "get_cached_ids_by_mal"):
            p = patch(f"app.lib.id_resolver.resolvers.{name}", return_value=None)
            p.start()
            self.addCleanup(p.stop)

    @patch("app.lib.id_resolver.resolvers.cache_ids")
    @patch("app.lib.id_resolver.resolvers.is_fallback_miss", return_value=False)
    @patch("app.lib.id_resolver.resolvers.get_client")
    async def test_anilist_hit_caches_and_returns_id(self, mock_get_client, mock_miss, mock_cache_ids):
        mock_client = MagicMock()
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "data": [
                {
                    "id": "354380",
                    "type": "mappings",
                    "attributes": {
                        "externalSite": "anilist/anime",
                        "externalId": "208025",
                    },
                    "relationships": {
                        "item": {
                            "data": {"type": "anime", "id": "50990"}
                        }
                    },
                }
            ],
            "included": [
                {
                    "id": "50990",
                    "type": "anime",
                    "attributes": {"canonicalTitle": "Dark Summoner"},
                }
            ],
        }
        mock_client.get = AsyncMock(return_value=mock_resp)
        mock_get_client.return_value = mock_client

        res = await kitsu_id_from_kitsu_mappings("anilist", "208025")
        self.assertEqual(res, "50990")
        mock_cache_ids.assert_called_once_with("50990", None, "208025")

    @patch("app.lib.id_resolver.resolvers.cache_ids")
    @patch("app.lib.id_resolver.resolvers.is_fallback_miss", return_value=False)
    @patch("app.lib.id_resolver.resolvers.get_client")
    async def test_mal_hit_caches_and_returns_id(self, mock_get_client, mock_miss, mock_cache_ids):
        mock_client = MagicMock()
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "data": [
                {
                    "id": "12345",
                    "type": "mappings",
                    "attributes": {
                        "externalSite": "myanimelist/anime",
                        "externalId": "54321",
                    },
                    "relationships": {
                        "item": {
                            "data": {"type": "anime", "id": "40001"}
                        }
                    },
                }
            ],
            "included": [
                {
                    "id": "40001",
                    "type": "anime",
                }
            ],
        }
        mock_client.get = AsyncMock(return_value=mock_resp)
        mock_get_client.return_value = mock_client

        res = await kitsu_id_from_kitsu_mappings("mal", "54321")
        self.assertEqual(res, "40001")
        mock_cache_ids.assert_called_once_with("40001", "54321", None)

    @patch("app.lib.id_resolver.resolvers.record_fallback_miss")
    @patch("app.lib.id_resolver.resolvers.is_fallback_miss", return_value=False)
    @patch("app.lib.id_resolver.resolvers.get_client")
    async def test_mismatched_external_id_ignored(self, mock_get_client, mock_miss, mock_record_miss):
        mock_client = MagicMock()
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "data": [
                {
                    "id": "12345",
                    "type": "mappings",
                    "attributes": {
                        "externalSite": "anilist/anime",
                        "externalId": "999999",  # Different ID!
                    },
                    "relationships": {
                        "item": {
                            "data": {"type": "anime", "id": "40001"}
                        }
                    },
                }
            ],
            "included": [{"id": "40001", "type": "anime"}],
        }
        mock_client.get = AsyncMock(return_value=mock_resp)
        mock_get_client.return_value = mock_client

        res = await kitsu_id_from_kitsu_mappings("anilist", "12345")
        self.assertIsNone(res)
        mock_record_miss.assert_called_once_with("kitsu_map_anilist", "12345", "No Kitsu mapping", ttl_hours=11)

    @patch("app.lib.id_resolver.resolvers.record_fallback_miss")
    @patch("app.lib.id_resolver.resolvers.is_fallback_miss", return_value=False)
    @patch("app.lib.id_resolver.resolvers.get_client")
    async def test_non_anime_included_ignored(self, mock_get_client, mock_miss, mock_record_miss):
        mock_client = MagicMock()
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "data": [
                {
                    "id": "12345",
                    "type": "mappings",
                    "attributes": {
                        "externalSite": "anilist/anime",
                        "externalId": "12345",
                    },
                    "relationships": {
                        "item": {
                            "data": {"type": "manga", "id": "40001"}  # Non-anime!
                        }
                    },
                }
            ],
            "included": [{"id": "40001", "type": "manga"}],
        }
        mock_client.get = AsyncMock(return_value=mock_resp)
        mock_get_client.return_value = mock_client

        res = await kitsu_id_from_kitsu_mappings("anilist", "12345")
        self.assertIsNone(res)
        mock_record_miss.assert_called_once_with("kitsu_map_anilist", "12345", "No Kitsu mapping", ttl_hours=11)

    @patch("app.lib.id_resolver.resolvers.record_fallback_miss")
    @patch("app.lib.id_resolver.resolvers.is_fallback_miss")
    @patch("app.lib.id_resolver.resolvers.get_client")
    async def test_http_200_empty_records_negative_and_skips_second_call(
        self, mock_get_client, mock_is_miss, mock_record_miss
    ):
        mock_is_miss.return_value = False
        mock_client = MagicMock()
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"data": []}
        mock_client.get = AsyncMock(return_value=mock_resp)
        mock_get_client.return_value = mock_client

        # Call 1: misses and records 12h negative entry
        res1 = await kitsu_id_from_kitsu_mappings("mal", "63468")
        self.assertIsNone(res1)
        mock_record_miss.assert_called_once_with("kitsu_map_mal", "63468", "No Kitsu mapping", ttl_hours=11)
        self.assertEqual(mock_client.get.call_count, 1)

        # Call 2: active negative cache skips HTTP call
        mock_is_miss.return_value = True
        res2 = await kitsu_id_from_kitsu_mappings("mal", "63468")
        self.assertIsNone(res2)
        self.assertEqual(mock_client.get.call_count, 1)

    @patch("app.lib.id_resolver.resolvers.record_fallback_miss")
    @patch("app.lib.id_resolver.resolvers.is_fallback_miss", return_value=False)
    @patch("app.lib.id_resolver.resolvers.get_client")
    async def test_transient_errors_no_negative_cache(self, mock_get_client, mock_miss, mock_record_miss):
        mock_client = MagicMock()
        mock_get_client.return_value = mock_client

        # 429 Rate Limit
        mock_resp_429 = MagicMock()
        mock_resp_429.status_code = 429
        mock_client.get = AsyncMock(return_value=mock_resp_429)
        res_429 = await kitsu_id_from_kitsu_mappings("anilist", "12345")
        self.assertIsNone(res_429)
        mock_record_miss.assert_not_called()

        # 500 Server Error
        mock_resp_500 = MagicMock()
        mock_resp_500.status_code = 500
        mock_client.get = AsyncMock(return_value=mock_resp_500)
        res_500 = await kitsu_id_from_kitsu_mappings("anilist", "12345")
        self.assertIsNone(res_500)
        mock_record_miss.assert_not_called()

        # Timeout / Network Error
        mock_client.get = AsyncMock(side_effect=asyncio.TimeoutError("Timeout"))
        res_to = await kitsu_id_from_kitsu_mappings("anilist", "12345")
        self.assertIsNone(res_to)
        mock_record_miss.assert_not_called()

    @patch("app.lib.id_resolver.resolvers.get_client")
    async def test_invalid_inputs_skip_http(self, mock_get_client):
        mock_client = MagicMock()
        mock_client.get = AsyncMock()
        mock_get_client.return_value = mock_client

        # Non-digit
        res1 = await kitsu_id_from_kitsu_mappings("anilist", "abc12")
        self.assertIsNone(res1)

        # Length > 12
        res2 = await kitsu_id_from_kitsu_mappings("anilist", "1234567890123")
        self.assertIsNone(res2)

        # Invalid site
        res3 = await kitsu_id_from_kitsu_mappings("invalid_site", "12345")
        self.assertIsNone(res3)

        mock_client.get.assert_not_called()


class TestKitsuSingleIDResolvers(unittest.IsolatedAsyncioTestCase):
    @patch("app.lib.id_resolver.resolvers.get_cached_ids_by_anilist", return_value=None)
    @patch("app.lib.id_resolver.resolvers.get_client")
    @patch("app.lib.id_resolver.resolvers.ensure_fribb_mappings", new_callable=AsyncMock)
    @patch("app.lib.id_resolver.resolvers.db")
    @patch("app.lib.id_resolver.resolvers.kitsu_id_from_kitsu_mappings")
    @patch("app.lib.id_resolver.resolvers._verified_title_fallback", new_callable=AsyncMock)
    async def test_resolve_anilist_to_kitsu_hits_kitsu_mapping_skips_title_fallback(
        self,
        mock_title_fallback,
        mock_kitsu_mappings,
        mock_db,
        mock_ensure_fribb,
        mock_get_client,
        mock_get_cached,
    ):
        mock_client = MagicMock()
        mock_resp = MagicMock()
        mock_resp.status_code = 404
        mock_client.get = AsyncMock(return_value=mock_resp)
        mock_get_client.return_value = mock_client
        mock_db.fribb_mappings.find_one.return_value = None

        mock_kitsu_mappings.return_value = "50990"

        res = await resolve_anilist_to_kitsu("208025")
        self.assertEqual(res, "50990")
        mock_kitsu_mappings.assert_called_once_with("anilist", "208025", mal_id=None)
        mock_title_fallback.assert_not_called()

    @patch("app.lib.id_resolver.resolvers.get_cached_ids_by_anilist", return_value=None)
    @patch("app.lib.id_resolver.resolvers.get_client")
    @patch("app.lib.id_resolver.resolvers.ensure_fribb_mappings", new_callable=AsyncMock)
    @patch("app.lib.id_resolver.resolvers.db")
    @patch("app.lib.id_resolver.resolvers.kitsu_id_from_kitsu_mappings")
    @patch("app.lib.id_resolver.resolvers._verified_title_fallback", new_callable=AsyncMock)
    async def test_resolve_anilist_to_kitsu_tries_discovered_mal_if_anilist_misses(
        self,
        mock_title_fallback,
        mock_kitsu_mappings,
        mock_db,
        mock_ensure_fribb,
        mock_get_client,
        mock_get_cached,
    ):
        # ani.zip returns mal_id="12345" but no kitsu_id
        mock_client = MagicMock()
        mock_resp_arm = MagicMock(status_code=404)
        mock_resp_anizp = MagicMock(status_code=200)
        mock_resp_anizp.json.return_value = {"mappings": {"mal_id": "12345"}}
        mock_client.get = AsyncMock(side_effect=[mock_resp_arm, mock_resp_anizp])
        mock_get_client.return_value = mock_client
        mock_db.fribb_mappings.find_one.return_value = None

        # First call ("anilist", "208025") -> None; second call ("mal", "12345") -> "50990"
        mock_kitsu_mappings.side_effect = [None, "50990"]

        res = await resolve_anilist_to_kitsu("208025")
        self.assertEqual(res, "50990")
        self.assertEqual(mock_kitsu_mappings.call_count, 2)
        mock_title_fallback.assert_not_called()

    @patch("app.lib.id_resolver.resolvers.get_cached_ids_by_mal", return_value=None)
    @patch("app.lib.id_resolver.resolvers.get_client")
    @patch("app.lib.id_resolver.resolvers.ensure_fribb_mappings", new_callable=AsyncMock)
    @patch("app.lib.id_resolver.resolvers.db")
    @patch("app.lib.id_resolver.resolvers.kitsu_id_from_kitsu_mappings")
    @patch("app.lib.id_resolver.resolvers._verified_title_fallback", new_callable=AsyncMock)
    async def test_resolve_mal_to_kitsu_hits_kitsu_mapping_skips_title_fallback(
        self,
        mock_title_fallback,
        mock_kitsu_mappings,
        mock_db,
        mock_ensure_fribb,
        mock_get_client,
        mock_get_cached,
    ):
        mock_client = MagicMock()
        mock_resp = MagicMock(status_code=404)
        mock_client.get = AsyncMock(return_value=mock_resp)
        mock_get_client.return_value = mock_client
        mock_db.fribb_mappings.find_one.return_value = None

        mock_kitsu_mappings.return_value = "40001"

        res = await resolve_mal_to_kitsu("54321")
        self.assertEqual(res, "40001")
        mock_kitsu_mappings.assert_called_once_with("mal", "54321", anilist_id=None)
        mock_title_fallback.assert_not_called()

    @patch("app.lib.id_resolver.resolvers.get_cached_ids_by_mal", return_value=None)
    @patch("app.lib.id_resolver.resolvers.get_client")
    @patch("app.lib.id_resolver.resolvers.ensure_fribb_mappings", new_callable=AsyncMock)
    @patch("app.lib.id_resolver.resolvers.db")
    @patch("app.lib.id_resolver.resolvers.kitsu_id_from_kitsu_mappings")
    @patch("app.lib.id_resolver.resolvers._verified_title_fallback", new_callable=AsyncMock)
    async def test_resolve_mal_to_kitsu_tries_discovered_anilist_if_mal_misses(
        self,
        mock_title_fallback,
        mock_kitsu_mappings,
        mock_db,
        mock_ensure_fribb,
        mock_get_client,
        mock_get_cached,
    ):
        # ARM discovers anilist_id="67890" but no kitsu
        mock_client = MagicMock()
        mock_resp_arm = MagicMock(status_code=200)
        mock_resp_arm.json.return_value = {"myanimelist": 54321, "anilist": "67890"}
        mock_resp_malsync = MagicMock(status_code=404)
        mock_client.get = AsyncMock(side_effect=[mock_resp_arm, mock_resp_malsync])
        mock_get_client.return_value = mock_client
        mock_db.fribb_mappings.find_one.return_value = None

        # First call ("mal", "54321") -> None; second call ("anilist", "67890") -> "40001"
        mock_kitsu_mappings.side_effect = [None, "40001"]

        res = await resolve_mal_to_kitsu("54321")
        self.assertEqual(res, "40001")
        self.assertEqual(mock_kitsu_mappings.call_count, 2)
        mock_title_fallback.assert_not_called()

    @patch("app.lib.id_resolver.resolvers.get_cached_ids_by_anilist", return_value=None)
    @patch("app.lib.id_resolver.resolvers.get_client")
    @patch("app.lib.id_resolver.resolvers.ensure_fribb_mappings", new_callable=AsyncMock)
    @patch("app.lib.id_resolver.resolvers.db")
    @patch("app.lib.id_resolver.resolvers.kitsu_id_from_kitsu_mappings", return_value=None)
    @patch("app.lib.id_resolver.resolvers.is_fallback_miss", return_value=False)
    @patch("app.lib.id_resolver.resolvers.fetch_anime_info_by_anilist_id")
    @patch("app.lib.id_resolver.resolvers._verified_title_fallback", new_callable=AsyncMock)
    async def test_resolve_falls_back_to_title_when_kitsu_mapping_misses(
        self,
        mock_title_fallback,
        mock_fetch_info,
        mock_miss,
        mock_kitsu_mappings,
        mock_db,
        mock_ensure_fribb,
        mock_get_client,
        mock_get_cached,
    ):
        mock_client = MagicMock()
        mock_resp = MagicMock(status_code=404)
        mock_client.get = AsyncMock(return_value=mock_resp)
        mock_get_client.return_value = mock_client
        mock_db.fribb_mappings.find_one.return_value = None

        mock_fetch_info.return_value = {"title": "Test Title", "mal_id": "111"}
        mock_title_fallback.return_value = "99999"

        res = await resolve_anilist_to_kitsu("208025")
        self.assertEqual(res, "99999")
        mock_title_fallback.assert_called_once()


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
