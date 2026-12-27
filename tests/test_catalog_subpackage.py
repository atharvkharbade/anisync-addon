import tests  # noqa: F401  isort: skip

import unittest
from unittest.mock import patch, MagicMock

import app.routes.catalog as catalog_pkg
from app.routes.catalog.discovery import (
    DISCOVERY_CAT_IDS,
    handle_discovery_catalog,
    trigger_discovery_catalogs_prefetch,
    update_discovery_catalogs_cache,
)
from app.routes.catalog.formatting import (
    _parse_stremio_filters,
    background_fetch_and_cache_filler,
    currently_fetching_pages,
    currently_fetching_pairs,
    format_catalog_metas,
    get_anilist_title,
    get_jikan_semaphore,
    get_kitsu_title,
    get_mal_title,
    get_simkl_display_title,
    is_nsfw_meta,
    parse_iso_timestamp,
)
from app.routes.catalog.recommendations import handle_recommendations_catalog
from app.routes.catalog.search import handle_search_catalog
from app.routes.catalog.sorting import (
    apply_catalog_dub_filter,
    extract_item_metadata_fields,
    get_catalog_sorting,
    is_catalog_dubbed_enabled,
    is_catalog_shuffle_enabled,
    sort_watchlist_items,
)
from app.routes.catalog.watchlist import (
    fetch_anilist_details_in_bulk,
    get_cached_anilist_user_anime_list,
    get_cached_mal_user_anime_list,
    get_cached_simkl_user_anime_list,
    handle_anilist_catalog,
    handle_combined_catalog,
    handle_mal_catalog,
    handle_simkl_catalog,
)


class TestCatalogSubpackage(unittest.TestCase):
    def test_reexports_on_package_root(self):
        """Verify all critical public functions and variables are re-exported on app.routes.catalog root."""
        expected_symbols = [
            "catalog_bp",
            "handle_root_catalog",
            "handle_catalog",
            "get_user",
            "store_user",
            "_parse_stremio_filters",
            "parse_iso_timestamp",
            "get_anilist_title",
            "get_kitsu_title",
            "get_mal_title",
            "get_simkl_display_title",
            "currently_fetching_pairs",
            "currently_fetching_pages",
            "get_jikan_semaphore",
            "background_fetch_and_cache_filler",
            "is_nsfw_meta",
            "format_catalog_metas",
            "extract_item_metadata_fields",
            "sort_watchlist_items",
            "get_catalog_sorting",
            "is_catalog_shuffle_enabled",
            "is_catalog_dubbed_enabled",
            "apply_catalog_dub_filter",
            "DISCOVERY_CAT_IDS",
            "update_discovery_catalogs_cache",
            "discovery_catalogs_loop",
            "trigger_discovery_catalogs_prefetch",
            "handle_discovery_catalog",
            "handle_search_catalog",
            "handle_recommendations_catalog",
            "get_cached_mal_user_anime_list",
            "get_cached_anilist_user_anime_list",
            "get_cached_simkl_user_anime_list",
            "fetch_anilist_details_in_bulk",
            "handle_combined_catalog",
            "handle_simkl_catalog",
            "handle_mal_catalog",
            "handle_anilist_catalog",
        ]
        for symbol in expected_symbols:
            self.assertTrue(
                hasattr(catalog_pkg, symbol),
                f"app.routes.catalog missing expected re-export: {symbol}",
            )

    def test_filter_parser_and_timestamp(self):
        """Verify _parse_stremio_filters and parse_iso_timestamp helper behavior."""
        filters = _parse_stremio_filters("skip=20&genre=Action%20Adventure&sort=score")
        self.assertEqual(filters["skip"], "20")
        self.assertEqual(filters["genre"], "Action Adventure")
        self.assertEqual(filters["sort"], "score")

        ts = parse_iso_timestamp("2026-03-01T12:00:00Z")
        self.assertGreater(ts, 1700000000)

        ts_invalid = parse_iso_timestamp("")
        self.assertEqual(ts_invalid, 0)

    def test_title_localization_helpers(self):
        """Verify get_anilist_title, get_kitsu_title, get_mal_title."""
        al_title = {"english": "Attack on Titan", "romaji": "Shingeki no Kyojin", "native": "進撃の巨人"}
        self.assertEqual(get_anilist_title(al_title, "english"), "Attack on Titan")
        self.assertEqual(get_anilist_title(al_title, "romaji"), "Shingeki no Kyojin")
        self.assertEqual(get_anilist_title(al_title, "japanese"), "進撃の巨人")

        kitsu_attrs = {"canonicalTitle": "Naruto", "titles": {"en": "Naruto EN", "en_jp": "Naruto JP"}}
        self.assertEqual(get_kitsu_title(kitsu_attrs, "english"), "Naruto EN")
        self.assertEqual(get_kitsu_title(kitsu_attrs, "romaji"), "Naruto JP")
        self.assertEqual(get_kitsu_title(kitsu_attrs, "default"), "Naruto")

        mal_node = {"title": "Death Note", "alternative_titles": {"en": "Death Note English", "ja": "デスノート"}}
        self.assertEqual(get_mal_title(mal_node, "english"), "Death Note English")
        self.assertEqual(get_mal_title(mal_node, "japanese"), "デスノート")
        self.assertEqual(get_mal_title(mal_node, "romaji"), "Death Note")

    def test_nsfw_detection(self):
        """Verify is_nsfw_meta detects adult titles and tags."""
        self.assertTrue(is_nsfw_meta({"is_adult": True}))
        self.assertTrue(is_nsfw_meta({"age_rating": "Rx - Hentai"}))
        self.assertTrue(is_nsfw_meta({"genres": ["Action", "Hentai"]}))
        self.assertFalse(is_nsfw_meta({"is_adult": False, "age_rating": "PG-13", "genres": ["Action", "Comedy"]}))

    def test_sorting_and_field_extraction(self):
        """Verify metadata extraction and sorting."""
        item = {
            "node": {
                "id": 1,
                "title": "Anime A",
                "num_episodes": 12,
                "start_season": {"year": 2021},
                "my_list_status": {"score": 8.0, "updated_at": "2023-01-01T00:00:00Z"},
            }
        }
        fields = extract_item_metadata_fields(item, "mal")
        self.assertEqual(fields["score"], 8.0)
        self.assertEqual(fields["episodes"], 12)
        self.assertEqual(fields["year"], 2021)
        self.assertGreater(fields["updated_at"], 0)

    def test_discovery_catalogs_list(self):
        """Verify standard discovery catalog IDs are defined."""
        self.assertIn("anisync_trending", DISCOVERY_CAT_IDS)
        self.assertIn("anisync_highest_rated", DISCOVERY_CAT_IDS)
        self.assertIn("anisync_most_popular", DISCOVERY_CAT_IDS)
        self.assertIn("anisync_top_airing", DISCOVERY_CAT_IDS)
        self.assertIn("anisync_seasonal", DISCOVERY_CAT_IDS)
        self.assertIn("anisync_schedule", DISCOVERY_CAT_IDS)
        self.assertIn("anisync_spotlight", DISCOVERY_CAT_IDS)

    @patch("app.routes.catalog.get_user")
    def test_mock_patch_get_user_backward_compatibility(self, mock_get_user):
        """Verify @patch('app.routes.catalog.get_user') operates seamlessly."""
        mock_get_user.return_value = {"uid": "mock123", "title_language": "english"}
        user = catalog_pkg.get_user("mock123")
        self.assertEqual(user["uid"], "mock123")
        mock_get_user.assert_called_once_with("mock123")


if __name__ == "__main__":
    unittest.main()
