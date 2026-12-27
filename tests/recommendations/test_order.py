import tests  # noqa: F401  isort: skip

import unittest
from unittest.mock import AsyncMock, patch

from quart import Quart

from app.routes.catalog import get_catalog_sorting, is_catalog_shuffle_enabled, sort_watchlist_items
from app.routes.catalog import recommendations as rec_route


class TestStableShuffle(unittest.IsolatedAsyncioTestCase):
    async def test_seeded_shuffle_stable_across_pages_and_distinct_per_catalog(self):
        app = Quart(__name__)
        items = [{"id": f"kitsu:{i}", "name": f"Anime {i}", "type": "series"} for i in range(1, 13)]
        cache = {"rec_items": list(items), "loved_items": list(items)}
        user = {
            "uid": "user-a10",
            "enable_recommendations": True,
            "catalog_configs": {
                "anisync_rec": {"shuffle": True},
                "anisync_loved": {"shuffle": True},
            },
        }

        async def fetch(catalog_id: str, skip: int, limit: int):
            async with app.test_request_context(f"/user-a10/catalog/anime/{catalog_id}.json?limit={limit}"):
                resp = await rec_route.handle_recommendations_catalog(
                    user, "user-a10", "anime", catalog_id, {"skip": str(skip), "limit": str(limit)},
                )
            return [m["id"] for m in (await resp.get_json())["metas"]]

        with (
            patch.object(rec_route, "get_cached_recommendations", return_value=cache),
            patch.object(rec_route, "trigger_recommendation_update_background"),
            patch.object(rec_route, "apply_catalog_dub_filter", AsyncMock(side_effect=lambda m, *a, **k: m)),
            patch.object(rec_route, "apply_content_filters", AsyncMock(side_effect=lambda m, *a, **k: m)),
            patch.object(rec_route, "format_catalog_metas_async", AsyncMock(side_effect=lambda m, *a, **k: m)),
        ):
            page1 = await fetch("anisync_rec", 0, 6)
            page2 = await fetch("anisync_rec", 6, 6)
            loved = await fetch("anisync_loved", 0, 12)

        combined = page1 + page2
        self.assertEqual(len(combined), 12)
        self.assertEqual(len(set(combined)), 12)
        self.assertEqual(set(combined), {m["id"] for m in items})
        self.assertNotEqual(combined, loved)


class TestRecommendationSorting(unittest.IsolatedAsyncioTestCase):

    def test_recommendation_sorting_by_year_and_popularity(self):
        """Recommendation items sort correctly by year, score, popularity."""
        rec_items = [
            {"name": "Older Classic", "year": 1998, "popularity": 50000, "score": 8.5},
            {"name": "Modern Hit", "year": 2023, "popularity": 150000, "score": 9.1},
            {"name": "Hidden Gem", "year": 2015, "popularity": 10000, "score": 7.9},
        ]
        
        # Sort by year descending
        sorted_by_year = sort_watchlist_items(rec_items, "year", "desc", tracker_type="stremio")
        self.assertEqual(sorted_by_year[0]["name"], "Modern Hit")
        self.assertEqual(sorted_by_year[-1]["name"], "Older Classic")

        # Sort by popularity descending
        sorted_by_pop = sort_watchlist_items(rec_items, "popularity", "desc", tracker_type="stremio")
        self.assertEqual(sorted_by_pop[0]["name"], "Modern Hit")
        self.assertEqual(sorted_by_pop[-1]["name"], "Hidden Gem")

        # Sort by score descending
        sorted_by_score = sort_watchlist_items(rec_items, "score", "desc", tracker_type="stremio")
        self.assertEqual(sorted_by_score[0]["name"], "Modern Hit")
        self.assertEqual(sorted_by_score[-1]["name"], "Hidden Gem")

    def test_recommendations_shuffle_guard_with_custom_sort(self):
        """Verify shuffle suppresses saved sort in favor of random shuffle, but explicit URL sort overrides shuffle."""
        user = {
            "catalog_shuffles": {"anisync_rec": True},
            "catalog_configs": {
                "anisync_rec": {"sort_by": "score", "sort_order": "desc"}
            }
        }
        is_custom_sort, sort_by, _ = get_catalog_sorting(user, "anisync_rec")
        shuffle_enabled = is_catalog_shuffle_enabled(user, "anisync_rec")
        
        # When shuffle is active in user settings, saved sort is suppressed
        self.assertFalse(is_custom_sort)
        self.assertTrue(shuffle_enabled)

        # But if the user explicitly passes sort_by in URL query, custom sort takes precedence
        is_url_custom, url_sort, _ = get_catalog_sorting(user, "anisync_rec", url_filters={"sort_by": "score"})
        self.assertTrue(is_url_custom)
        self.assertEqual(url_sort, "score")
