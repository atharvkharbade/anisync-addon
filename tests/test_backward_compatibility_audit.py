import tests  # noqa: F401  isort: skip

import unittest
from unittest.mock import patch, MagicMock
import json

from app.factory import create_app
from app.routes.manifest import user_manifest
from app.routes.catalog import get_catalog_sorting, is_catalog_shuffle_enabled, format_catalog_metas, sort_watchlist_items
from app.services.poster import get_rpdb_poster_url
from app.routes.utils import is_valid_user_id

app = create_app()

class TestBackwardCompatibilityAudit(unittest.IsolatedAsyncioTestCase):
    """
    Exhaustive tests verifying full backward compatibility for existing users
    and systems created on older versions (main branch).
    """

    def setUp(self):
        # 1. Pure Legacy User Document (as stored in MongoDB on main branch)
        self.legacy_user = {
            "uid": "10000001",
            "catalogs": ["anisync_trending", "anisync_most_popular", "mal_watching"],
            # Legacy dictionaries without catalog_configs
            "catalog_shapes": {"anisync_trending": "landscape"},
            "catalog_titles": {"anisync_trending": "Trending Anime Now"},
            "catalog_placements": {"anisync_trending": "discover_only"},
            "catalog_sorts": {"anisync_trending": {"by": "score", "order": "desc"}},
            "catalog_shuffles": {"anisync_most_popular": True},
            "custom_sort_enabled": True,
            "custom_sort_watching_by": "release_date",
            "custom_sort_watching_order": "asc",
            # Legacy poster settings (before multi-provider feature)
            "poster_provider": None,
            "rpdb_api_key": "t0-legacydummykey",
            "enable_discovery_catalogs": True,
        }

        # 2. Modern User Document with catalog_configs
        self.modern_user = {
            "uid": "guest_0123456789abcdef",
            "is_guest": True,
            "catalogs": ["anisync_trending", "anisync_seasonal"],
            "catalog_configs": {
                "anisync_trending": {
                    "shape": "landscape",
                    "title": "Top Picks",
                    "placement": "discover_only",
                    "sort_by": "year",
                    "sort_order": "asc",
                    "shuffle": False,
                },
                "anisync_seasonal": {
                    "shape": "poster",
                    "shuffle": True,
                }
            },
            "poster_provider": "top_poster",
            "top_poster_key": "top_key_123",
        }

    # --- 1. Manifest Compatibility ---

    @patch("app.routes.install_access.lookup_user_key")
    async def test_legacy_user_manifest_honors_all_legacy_dictionaries(self, mock_user):
        """Verify that a legacy user with only catalog_shapes/titles/placements produces correct manifest."""
        mock_user.return_value = (self.legacy_user, "token")

        async with app.test_request_context("/10000001/manifest.json"):
            resp = await user_manifest("10000001")
            self.assertEqual(resp.status_code, 200)
            data = json.loads((await resp.get_data()).decode("utf-8"))

        cats = {c["id"]: c for c in data.get("catalogs", [])}
        self.assertIn("anisync_trending", cats)
        trending = cats["anisync_trending"]

        # Shape from legacy catalog_shapes
        self.assertEqual(trending.get("posterShape"), "landscape")
        # Title from legacy catalog_titles
        self.assertEqual(trending.get("name"), "Trending Anime Now")
        # Placement from legacy catalog_placements
        self.assertEqual(trending.get("showInHome"), False)

        # Most Popular catalog (default poster shape)
        self.assertIn("anisync_most_popular", cats)
        self.assertEqual(cats["anisync_most_popular"].get("posterShape"), "poster")

    @patch("app.routes.install_access.lookup_user_key")
    async def test_modern_user_manifest_honors_catalog_configs(self, mock_user):
        """Verify that a user with catalog_configs produces correct manifest."""
        mock_user.return_value = (self.modern_user, "token")

        async with app.test_request_context("/guest_0123456789abcdef/manifest.json"):
            resp = await user_manifest("guest_0123456789abcdef")
            self.assertEqual(resp.status_code, 200)
            data = json.loads((await resp.get_data()).decode("utf-8"))

        cats = {c["id"]: c for c in data.get("catalogs", [])}
        self.assertIn("anisync_trending", cats)
        trending = cats["anisync_trending"]

        self.assertEqual(trending.get("posterShape"), "landscape")
        self.assertEqual(trending.get("name"), "Top Picks")
        self.assertEqual(trending.get("showInHome"), False)

    # --- 2. Sorting & Shuffle Compatibility ---

    def test_legacy_catalog_sorting_and_shuffle(self):
        """Verify get_catalog_sorting and is_catalog_shuffle_enabled on legacy user data."""
        # A. Per-catalog legacy sort
        is_custom, sort_by, sort_order = get_catalog_sorting(self.legacy_user, "anisync_trending")
        self.assertTrue(is_custom)
        self.assertEqual(sort_by, "score")
        self.assertEqual(sort_order, "desc")

        # B. Fallback to category-wide legacy sort when per-catalog is not set
        is_custom_cat, cat_sort_by, cat_sort_order = get_catalog_sorting(
            self.legacy_user, "mal_watching", default_category_key="watching"
        )
        self.assertTrue(is_custom_cat)
        self.assertEqual(cat_sort_by, "release_date")
        self.assertEqual(cat_sort_order, "asc")

        # C. Legacy shuffle dictionary
        self.assertTrue(is_catalog_shuffle_enabled(self.legacy_user, "anisync_most_popular"))
        self.assertFalse(is_catalog_shuffle_enabled(self.legacy_user, "anisync_trending"))

    def test_url_filter_override_over_saved_settings(self):
        """Verify that dynamic URL extras from Stremio override saved user settings."""
        url_filters = {"sort_by": "title", "sort_order": "asc"}
        is_custom, sort_by, sort_order = get_catalog_sorting(
            self.legacy_user, "anisync_trending", url_filters=url_filters
        )
        self.assertTrue(is_custom)
        self.assertEqual(sort_by, "title")
        self.assertEqual(sort_order, "asc")

    def test_shuffle_suppresses_saved_sorting(self):
        """Verify that when shuffle is enabled, saved sorting is suppressed so shuffle takes effect."""
        user_with_both = {
            "catalog_configs": {
                "anisync_seasonal": {"sort_by": "score", "shuffle": True}
            }
        }
        is_custom, sort_by, _ = get_catalog_sorting(user_with_both, "anisync_seasonal")
        self.assertFalse(is_custom)
        self.assertEqual(sort_by, "default")
        self.assertTrue(is_catalog_shuffle_enabled(user_with_both, "anisync_seasonal"))

    # --- 3. Poster Provider Compatibility ---

    def test_legacy_rpdb_user_backward_compatibility(self):
        """Verify that an existing user with rpdb_api_key but poster_provider=None still resolves RPDB."""
        url = get_rpdb_poster_url(
            user=self.legacy_user,
            media_type="anime",
            kitsu_id="12",
            imdb_id="tt0388629",
            fallback_poster="https://example.com/clean.jpg",
            shape="poster"
        )
        # Should generate an RPDB URL using the legacy rpdb_api_key
        self.assertIn("api.ratingposterdb.com", url)
        self.assertIn("t0-legacydummykey", url)
        self.assertIn("poster-default", url)

    def test_custom_poster_pattern_shape_fallback(self):
        """Verify that custom providers without landscape placeholders fall back to original in landscape mode."""
        custom_user = {
            "poster_provider": "custom",
            "custom_poster_pattern": "https://images.metahub.space/poster/medium/{imdb_id}/img.jpg"
        }
        # In portrait mode, uses pattern
        url_portrait = get_rpdb_poster_url(
            user=custom_user,
            media_type="anime",
            resolved_ids={"imdb_id": "tt1234567"},
            fallback_poster="https://example.com/cover.jpg",
            shape="poster"
        )
        self.assertEqual(url_portrait, "https://images.metahub.space/poster/medium/tt1234567/img.jpg")

        # In landscape mode, falls back to original clean cover so 2:3 image is not stretched/distorted
        url_landscape = get_rpdb_poster_url(
            user=custom_user,
            media_type="anime",
            resolved_ids={"imdb_id": "tt1234567"},
            fallback_poster="https://example.com/cover.jpg",
            shape="landscape"
        )
        self.assertEqual(url_landscape, "https://example.com/cover.jpg")

    def test_custom_poster_pattern_with_shape_placeholder(self):
        """Verify that custom patterns with {shape} and {endpoint} dynamically substitute them."""
        custom_user = {
            "poster_provider": "custom",
            "custom_poster_pattern": "https://cdn.example/{shape}/{endpoint}/{imdb_id}.jpg"
        }
        url_land = get_rpdb_poster_url(
            user=custom_user,
            media_type="anime",
            resolved_ids={"imdb_id": "tt9999999"},
            fallback_poster="https://example.com/cover.jpg",
            shape="landscape"
        )
        self.assertEqual(url_land, "https://cdn.example/landscape/backdrop-default/tt9999999.jpg")

    # --- 4. Catalog Metas Formatting & Landscape Handling ---

    def test_format_catalog_metas_preserves_shape_and_badges(self):
        """Verify format_catalog_metas outputs correct posterShape and preserves background badge."""
        raw_items = [
            {
                "id": "kitsu:1",
                "name": "Cowboy Bebop",
                "poster": "https://example.com/poster.jpg",
                "background": "https://example.com/backdrop.jpg",
                "is_badge": True,
                "badge_base_url": "https://anisync.example/poster/10000001/kitsu:1.jpg",
                "badge_query_params": {"url": "https://example.com/poster.jpg", "badge": "new"}
            }
        ]

        formatted = format_catalog_metas(raw_items, self.legacy_user, "anime", "anisync_trending")
        self.assertEqual(len(formatted), 1)
        item = formatted[0]

        # Trending is configured as landscape for legacy_user
        self.assertEqual(item["posterShape"], "landscape")
        # Poster should point to landscape badge
        self.assertIn("badge=new", item["poster"])
        self.assertIn("shape=landscape", item["poster"])
        # Background should also have landscape badge for clients like Nuvio
        self.assertIn("badge=new", item["background"])

    # --- 5. User ID Validation & Security ---

    def test_user_id_validation(self):
        """Verify standard IDs and guest IDs are valid while dangerous inputs are blocked."""
        self.assertTrue(is_valid_user_id("10000001"))
        self.assertTrue(is_valid_user_id("legacyuser12345"))
        self.assertTrue(is_valid_user_id("guest_0123456789abcdef"))
        self.assertTrue(is_valid_user_id("my-custom_user-99"))

        # Path traversal and injection attacks blocked
        self.assertFalse(is_valid_user_id("../etc/passwd"))
        self.assertFalse(is_valid_user_id("user/../../bad"))
        self.assertFalse(is_valid_user_id("user\x00"))
        self.assertFalse(is_valid_user_id("ab"))  # Too short (<3)
        self.assertFalse(is_valid_user_id("a" * 65))  # Too long (>64)


if __name__ == "__main__":
    unittest.main()
