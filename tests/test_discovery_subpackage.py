import tests  # noqa: F401  isort: skip

import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from app.factory import create_app
from app.routes.catalog.discovery import (
    DISCOVERY_CAT_IDS,
    build_anilist_discovery_queries,
    discovery_catalogs_loop,
    fetch_kitsu_discovery,
    handle_discovery_catalog,
    trigger_discovery_catalogs_prefetch,
    update_discovery_catalogs_cache,
)


class TestDiscoverySubpackage(unittest.IsolatedAsyncioTestCase):
    def test_reexports(self):
        """Verify all required symbols exist on the root discovery subpackage."""
        self.assertIsInstance(DISCOVERY_CAT_IDS, list)
        self.assertIn("anisync_trending", DISCOVERY_CAT_IDS)
        self.assertTrue(callable(build_anilist_discovery_queries))
        self.assertTrue(callable(fetch_kitsu_discovery))
        self.assertTrue(callable(update_discovery_catalogs_cache))
        self.assertTrue(callable(discovery_catalogs_loop))
        self.assertTrue(callable(trigger_discovery_catalogs_prefetch))
        self.assertTrue(callable(handle_discovery_catalog))

    def test_build_query(self):
        queries = build_anilist_discovery_queries("FALL", "WINTER", 2026, 2027)
        self.assertEqual([q.count(": Page(") for q in queries], [8, 8])
        query = "\n".join(queries)
        self.assertIn("trending: Page(page: 1, perPage: 50)", query)
        self.assertIn("season: FALL, seasonYear: 2026", query)
        self.assertIn("season: WINTER, seasonYear: 2027", query)

    async def test_disabled_discovery(self):
        app = create_app()
        user = {"enable_discovery_catalogs": False}
        async with app.test_request_context("/123/catalog/anime/anisync_trending.json"):
            resp = await handle_discovery_catalog(user, "123", "anime", "anisync_trending", {})
            data = await resp.get_json()
            self.assertEqual(data.get("metas"), [])

    @patch("app.routes.catalog.discovery.handler.db")
    async def test_discovery_cached_hit(self, mock_db):
        app = create_app()
        mock_col = MagicMock()
        mock_db.get_collection.return_value = mock_col
        mock_col.find_one.return_value = {
            "catalog_id": "anisync_trending",
            "metas": [
                {
                    "id": "kitsu:1234",
                    "type": "series",
                    "name": "Test Anime",
                    "poster": "https://example.com/poster.jpg",
                }
            ],
            "expires_at": None,
        }

        user = {"enable_discovery_catalogs": True}
        async with app.test_request_context("/123/catalog/anime/anisync_trending.json"):
            resp = await handle_discovery_catalog(user, "123", "anime", "anisync_trending", {})
            data = await resp.get_json()
            self.assertEqual(len(data.get("metas", [])), 1)
            self.assertEqual(data["metas"][0]["id"], "kitsu:1234")

    @patch("app.routes.catalog.discovery.fetchers.fetch_kitsu_discovery", new_callable=AsyncMock)
    @patch("app.routes.catalog.discovery.fetchers.get_airing_schedule", new_callable=AsyncMock)
    @patch("app.routes.catalog.discovery.fetchers.get_season_now", new_callable=AsyncMock)
    @patch("app.routes.catalog.discovery.fetchers.get_top_anime", new_callable=AsyncMock)
    async def test_fetch_supplemental_discovery_data_all_12_keys(
        self, mock_top, mock_season, mock_schedule, mock_kitsu
    ):
        from app.routes.catalog.discovery.fetchers import fetch_supplemental_discovery_data

        mock_top.return_value = [{"title": "Top Anime"}]
        mock_season.return_value = [{"title": "Season Anime"}]
        mock_schedule.return_value = [{"title": "Schedule Anime"}]
        mock_kitsu.return_value = [{"attributes": {"canonicalTitle": "Kitsu Anime"}}]

        result = await fetch_supplemental_discovery_data()

        # All 12 lists must be populated with zero exceptions or UnboundLocalError
        expected_keys = [
            "jikan_pop",
            "jikan_airing",
            "jikan_top",
            "jikan_movies",
            "jikan_season_now",
            "jikan_schedule",
            "jikan_fav",
            "kitsu_pop",
            "kitsu_rating",
            "kitsu_airing",
            "kitsu_season",
            "kitsu_movie",
        ]
        for key in expected_keys:
            self.assertIn(key, result)
            self.assertGreater(len(result[key]), 0, f"Expected non-empty list for key {key}")

        # Assert every Kitsu query limits to at most 20 to respect Kitsu API hard-cap
        import urllib.parse

        for call in mock_kitsu.call_args_list:
            query_str = call[0][0]
            parsed = urllib.parse.parse_qs(urllib.parse.unquote(query_str))
            limit = int(parsed.get("page[limit]", [0])[0])
            self.assertLessEqual(limit, 20, f"Kitsu query exceeded max limit of 20: {query_str}")


if __name__ == "__main__":
    unittest.main()
