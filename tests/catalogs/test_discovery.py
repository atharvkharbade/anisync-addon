import tests  # noqa: F401  isort: skip

import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import mongomock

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
from app.routes.catalog.discovery import builder as discovery_builder
from app.routes.catalog.discovery.fetchers import parse_kitsu_discovery_payload
from app.routes.catalog.sorting import apply_content_filters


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


class TestDiscoveryKitsuResolution(unittest.IsolatedAsyncioTestCase):
    DEFAULT_SUPP = {
        "jikan_pop": [],
        "jikan_airing": [],
        "jikan_top": [],
        "jikan_movies": [],
        "jikan_season_now": [],
        "jikan_schedule": [],
        "jikan_fav": [],
        "kitsu_pop": [],
        "kitsu_rating": [],
        "kitsu_airing": [],
        "kitsu_season": [],
        "kitsu_movie": [],
    }

    @patch("app.routes.catalog.discovery.builder.fetch_supplemental_discovery_data", new_callable=AsyncMock)
    @patch("app.routes.catalog.discovery.builder.anilist_api._gql", new_callable=AsyncMock)
    @patch("app.routes.catalog.discovery.builder.bulk_resolve_to_kitsu", new_callable=AsyncMock)
    @patch("app.routes.catalog.discovery.builder.kitsu_id_from_kitsu_mappings", new_callable=AsyncMock)
    @patch("app.routes.catalog.discovery.builder.db")
    async def test_discovery_resolves_unmapped_item_via_helper(
        self,
        mock_db,
        mock_kitsu_mappings,
        mock_bulk_resolve,
        mock_anilist_gql,
        mock_fetch_supp,
    ):
        mock_col = MagicMock()
        mock_col.find_one.return_value = None
        mock_col.update_one.return_value.matched_count = 0
        mock_db.get_collection.return_value = mock_col
        mock_fetch_supp.return_value = self.DEFAULT_SUPP
        # GQL returns an unmapped media item 208025
        mock_anilist_gql.return_value = {
            "data": {
                "trending": {
                    "media": [
                        {
                            "id": 208025,
                            "idMal": None,
                            "title": {"english": "Dark Summoner"},
                            "format": "TV",
                        }
                    ]
                }
            }
        }
        mock_bulk_resolve.return_value = {}  # Misses in cache/ARM/ani.zip
        mock_kitsu_mappings.return_value = "50990"  # Resolved by Kitsu endpoint

        res = await update_discovery_catalogs_cache()
        trending_cards = res.get("anisync_trending") or []
        card_ids = [c["id"] for c in trending_cards]
        self.assertIn("kitsu:50990", card_ids)
        mock_kitsu_mappings.assert_called_once_with("anilist", "208025", mal_id=None)

    @patch("app.routes.catalog.discovery.builder.fetch_supplemental_discovery_data", new_callable=AsyncMock)
    @patch("app.routes.catalog.discovery.builder.anilist_api._gql", new_callable=AsyncMock)
    @patch("app.routes.catalog.discovery.builder.bulk_resolve_to_kitsu", new_callable=AsyncMock)
    @patch("app.routes.catalog.discovery.builder.kitsu_id_from_kitsu_mappings", new_callable=AsyncMock)
    @patch("app.routes.catalog.discovery.builder.db")
    async def test_discovery_caps_at_60_lookups(
        self,
        mock_db,
        mock_kitsu_mappings,
        mock_bulk_resolve,
        mock_anilist_gql,
        mock_fetch_supp,
    ):
        mock_col = MagicMock()
        mock_col.find_one.return_value = None
        mock_col.update_one.return_value.matched_count = 0
        mock_db.get_collection.return_value = mock_col
        mock_fetch_supp.return_value = self.DEFAULT_SUPP
        # Create 75 unmapped items
        media_items = [
            {"id": i, "idMal": None, "title": {"english": f"Anime {i}"}, "format": "TV"}
            for i in range(1000, 1075)
        ]
        mock_anilist_gql.return_value = {"data": {"trending": {"media": media_items}}}
        mock_bulk_resolve.return_value = {}
        mock_kitsu_mappings.return_value = None

        await update_discovery_catalogs_cache()
        self.assertLessEqual(mock_kitsu_mappings.call_count, 60)

    @patch("app.routes.catalog.discovery.builder.fetch_supplemental_discovery_data", new_callable=AsyncMock)
    @patch("app.routes.catalog.discovery.builder.anilist_api._gql", new_callable=AsyncMock)
    @patch("app.routes.catalog.discovery.builder.bulk_resolve_to_kitsu", new_callable=AsyncMock)
    @patch("app.routes.catalog.discovery.builder.kitsu_id_from_kitsu_mappings", new_callable=AsyncMock)
    @patch("app.routes.catalog.discovery.builder.db")
    async def test_discovery_respects_25s_timeout(
        self,
        mock_db,
        mock_kitsu_mappings,
        mock_bulk_resolve,
        mock_anilist_gql,
        mock_fetch_supp,
    ):
        mock_col = MagicMock()
        mock_col.find_one.return_value = None
        mock_col.update_one.return_value.matched_count = 0
        mock_db.get_collection.return_value = mock_col
        mock_fetch_supp.return_value = self.DEFAULT_SUPP
        mock_anilist_gql.return_value = {
            "data": {
                "trending": {
                    "media": [
                        {"id": 99999, "idMal": None, "title": {"english": "Hanging Anime"}, "format": "TV"}
                    ]
                }
            }
        }
        mock_bulk_resolve.return_value = {}

        # Simulate hanging helper that exceeds 25s timeout
        async def _hanging_helper(*args, **kwargs):
            await asyncio.sleep(30.0)
            return "55555"

        mock_kitsu_mappings.side_effect = _hanging_helper

        # Patch asyncio.wait_for inside builder to use a very small timeout for fast testing
        with patch("asyncio.wait_for", side_effect=asyncio.TimeoutError()):
            res = await update_discovery_catalogs_cache()
            self.assertIsInstance(res, dict)


class TestDiscoveryUnmappedCards(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # These cases are about dropping unmapped cards; keep the live Kitsu mapping lookup out of them.
        for target in ("app.routes.catalog.discovery.builder.kitsu_id_from_kitsu_mappings",
                       "app.routes.catalog.search.kitsu_id_from_kitsu_mappings"):
            p = patch(target, AsyncMock(return_value=None))
            p.start()
            self.addCleanup(p.stop)
        # The mocked db answers every query with the same rows, which the NSFW-ID check would read as "known R18".
        p = patch("app.routes.catalog.formatting.get_known_nsfw_kitsu_ids", return_value=set())
        p.start()
        self.addCleanup(p.stop)

    @patch("app.routes.catalog.discovery.builder.db")
    @patch("app.routes.catalog.discovery.builder.anilist_api._gql")
    @patch("app.routes.catalog.discovery.builder.fetch_supplemental_discovery_data")
    @patch("app.routes.catalog.discovery.builder.bulk_resolve_to_kitsu")
    async def test_builder_drops_unmapped_cards(
        self, mock_bulk_resolve, mock_supp, mock_gql, mock_db
    ):
        mock_gql.return_value = {
            "data": {
                "trending": {
                    "media": [
                        {"id": 1, "idMal": 10, "title": {"english": "Mapped Show"}},
                        {"id": 2, "idMal": 20, "title": {"english": "Unmapped Show"}},
                    ]
                }
            }
        }
        mock_supp.return_value = {
            "jikan_pop": [],
            "jikan_airing": [
                {"mal_id": 10, "title": "Mapped Show Jikan"},
                {"mal_id": 999, "title": "Unmapped Show Jikan"},
            ],
            "jikan_top": [],
            "jikan_movies": [],
            "jikan_season_now": [],
            "jikan_schedule": [],
            "jikan_fav": [],
            "kitsu_pop": [],
            "kitsu_rating": [],
            "kitsu_airing": [],
            "kitsu_season": [],
            "kitsu_movie": [],
        }
        mock_bulk_resolve.return_value = {
            "anilist:1": "100",
            "mal:10": "100",
        }

        mock_col = MagicMock()
        mock_db.get_collection.return_value = mock_col

        result = await update_discovery_catalogs_cache()
        trending_metas = result.get("anisync_trending", [])

        self.assertTrue(len(trending_metas) > 0)
        for m in trending_metas:
            self.assertTrue(m["id"].startswith("kitsu:"), f"Expected kitsu: id but got {m['id']}")
            self.assertFalse(m["id"].startswith("mal:"))
            self.assertFalse(m["id"].startswith("anilist:"))

        stremio_ids = [m["id"] for m in trending_metas]
        self.assertEqual(stremio_ids, ["kitsu:100"])


class TestKitsuCategories(unittest.IsolatedAsyncioTestCase):

    async def test_kitsu_discovery_categories_and_filter_safety_net(self):
        payload = {
            "data": [
                {
                    "id": "856",
                    "type": "anime",
                    "attributes": {
                        "canonicalTitle": "Crayon Shin-chan",
                        "titles": {"en": "Crayon Shin-chan", "en_jp": "Crayon Shin-chan"},
                        "posterImage": {"large": "https://media.kitsu.app/856.jpg"},
                        "subtype": "TV",
                        "status": "current",
                        "startDate": "1992-04-13",
                        "averageRating": "75.0",
                        "episodeCount": 1200,
                        "synopsis": "Shin-chan.",
                    },
                    "relationships": {
                        "categories": {"data": [{"type": "categories", "id": "1"}, {"type": "categories", "id": "2"}, {"type": "categories", "id": "3"}]}
                    },
                }
            ],
            "included": [
                {"id": "1", "type": "categories", "attributes": {"title": "Comedy"}},
                {"id": "2", "type": "categories", "attributes": {"title": "Science Fiction"}},
                {"id": "3", "type": "categories", "attributes": {"title": "Slapstick"}},
            ],
        }
        items = parse_kitsu_discovery_payload(payload)
        self.assertEqual(items[0]["_categories"], ["Comedy", "Science Fiction", "Slapstick"])

        db = mongomock.MongoClient().test
        supp = {k: [] for k in (
            "jikan_pop", "jikan_airing", "jikan_top", "jikan_movies", "jikan_season_now",
            "jikan_schedule", "jikan_fav", "kitsu_pop", "kitsu_rating", "kitsu_airing",
            "kitsu_season", "kitsu_movie",
        )}
        supp["kitsu_airing"] = items
        with (
            patch.object(discovery_builder, "db", db),
            patch.object(discovery_builder.anilist_api, "_gql", new=AsyncMock(return_value={"data": {}})),
            patch.object(discovery_builder, "fetch_supplemental_discovery_data", new=AsyncMock(return_value=supp)),
            patch.object(discovery_builder, "bulk_resolve_to_kitsu", new=AsyncMock(return_value={})),
            patch("app.services.kitsu_art.fill_missing_posters", new=AsyncMock()),
            patch("app.api.mal.get_anime_ranking", new=AsyncMock(return_value=[])),
            patch("app.api.mal.get_seasonal_anime", new=AsyncMock(return_value=[])),
            patch("app.lib.meta_providers.bg_warm_anizip", new=AsyncMock()),
        ):
            built = await discovery_builder.update_discovery_catalogs_cache()

        shinchan = built["anisync_trending"][0]
        self.assertEqual(shinchan["genres"], ["Comedy", "Sci-Fi"])
        self.assertEqual(shinchan["tags"], ["Slapstick"])

        # apply_content_filters drops Shin-chan when Comedy is excluded
        filtered = await apply_content_filters(
            [shinchan], {"excluded_genres": ["Comedy"]}, "anisync_trending", context="catalog"
        )
        self.assertEqual(filtered, [])

        # Narrow safety net: Kitsu-only row with empty genres is dropped ONLY when exclusions are active
        kitsu_empty = {"id": "kitsu:5443", "kitsu_id": "5443", "anilist_id": None, "mal_id": None, "genres": []}
        other_empty = {"id": "kitsu:1", "kitsu_id": "1", "anilist_id": "1", "mal_id": "1", "genres": []}
        self.assertEqual(
            await apply_content_filters([kitsu_empty, other_empty], {}, "anisync_trending", context="catalog"),
            [kitsu_empty, other_empty],
        )
        self.assertEqual(
            await apply_content_filters(
                [kitsu_empty, other_empty], {"excluded_genres": ["Comedy"]}, "anisync_trending", context="catalog"
            ),
            [other_empty],
        )
