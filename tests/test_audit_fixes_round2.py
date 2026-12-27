import tests  # noqa: F401  isort: skip

import unittest
from PIL import Image

from app.routes.catalog import get_catalog_sorting, is_catalog_shuffle_enabled, sort_watchlist_items
from app.routes.manifest import user_manifest
import app.routes.poster
import app.routes.meta


from unittest.mock import patch
import json
from app.factory import create_app
app = create_app()


class TestAuditFixesRound2(unittest.IsolatedAsyncioTestCase):
    def test_pil_max_image_pixels_guard(self):
        """Verify Image.MAX_IMAGE_PIXELS is set to 25M pixels to guard against DoS."""
        self.assertLessEqual(Image.MAX_IMAGE_PIXELS, 25_000_000)

    @patch("app.routes.install_access.lookup_user_key")
    async def test_manifest_reads_catalog_configs_shape(self, mock_user):
        """Manifest reads shape from catalog_configs."""
        mock_user.return_value = ({
            "uid": "10000001",
            "enable_discovery_catalogs": True,
            "catalogs": ["anisync_trending", "anisync_highest_rated"],
            "catalog_configs": {
                "anisync_trending": {"shape": "landscape"},
                "anisync_highest_rated": {"shape": "poster"},
            },
            "catalog_shapes": {},  # Empty legacy dict
        }, "token")
        async with app.test_request_context("/10000001/manifest.json"):
            resp = await user_manifest("10000001")
            self.assertEqual(resp.status_code, 200)
            manifest = json.loads((await resp.get_data()).decode("utf-8"))
        catalogs = {c["id"]: c for c in manifest.get("catalogs", [])}
        
        self.assertIn("anisync_trending", catalogs)
        self.assertEqual(catalogs["anisync_trending"]["posterShape"], "landscape")
        self.assertIn("anisync_highest_rated", catalogs)
        self.assertEqual(catalogs["anisync_highest_rated"]["posterShape"], "poster")

    def test_get_catalog_sorting_url_filters(self):
        """get_catalog_sorting honors url_filters."""
        user = {"catalog_configs": {}}
        url_filters = {"sort_by": "release_date", "sort_order": "asc"}
        
        is_custom, sort_by, sort_order = get_catalog_sorting(
            user, "anisync_trending", "watching", url_filters=url_filters
        )
        self.assertTrue(is_custom)
        self.assertEqual(sort_by, "release_date")
        self.assertEqual(sort_order, "asc")

    def test_get_catalog_sorting_url_filters_default_fallback(self):
        """Verify that if url_filters has sort_by='default', it falls back to DB configs."""
        user = {
            "catalog_configs": {
                "anisync_trending": {"sort_by": "score", "sort_order": "desc"}
            }
        }
        url_filters = {"sort_by": "default"}
        is_custom, sort_by, sort_order = get_catalog_sorting(
            user, "anisync_trending", "watching", url_filters=url_filters
        )
        self.assertTrue(is_custom)
        self.assertEqual(sort_by, "score")
        self.assertEqual(sort_order, "desc")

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


if __name__ == "__main__":
    unittest.main()
