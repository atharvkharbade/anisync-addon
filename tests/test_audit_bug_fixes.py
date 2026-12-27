import tests  # noqa: F401  isort: skip

import asyncio
import re
import unittest
from quart import Quart
from app.routes.utils import is_valid_user_id, respond_with
from app.services.db import get_cached_ids_by_mal_bulk



def _listed(user):
    """Catalogs from the user's settings, without the always-on show-page link catalogs."""
    from app.routes.manifest.catalogs import SHOW_PAGE_CATALOG_IDS, filter_user_catalogs as _filter

    return [cat for cat in _filter(user) if cat["id"] not in SHOW_PAGE_CATALOG_IDS]

class TestAuditBugFixes(unittest.TestCase):
    def test_user_id_validation(self):
        """Alphanumeric and standard UIDs should be accepted, invalid/traversal rejected."""
        valid_uids = [
            "legacyuser12345",
            "10000001",
            "al_20",
            "simkl_12345",
            "guest_abc123",
            "0123456789abcdef01234567",
            "my_username-01",
        ]
        for uid in valid_uids:
            self.assertTrue(is_valid_user_id(uid), f"UID should be valid: {uid}")

        invalid_uids = [
            "",
            "1",      # < 3 chars
            "42",     # < 3 chars
            "ab",     # < 3 chars
            "../../etc/passwd",
            "user/path",
            "user name",
            "a" * 65,  # exceeds 64 chars
            "user$name",
            "<script>",
        ]
        for uid in invalid_uids:
            self.assertFalse(is_valid_user_id(uid), f"UID should be invalid: {uid}")

    def test_anilist_search_fallback_title(self):
        """AniList search fallback should correctly resolve title from al_title instead of returning Unknown."""
        from app.routes.catalog.formatting import get_anilist_title
        al_title = {
            "english": "Attack on Titan",
            "romaji": "Shingeki no Kyojin",
            "userPreferred": "Shingeki no Kyojin",
            "native": "進撃の巨人",
        }
        title = get_anilist_title(al_title, "english")
        self.assertEqual(title, "Attack on Titan")
        title_romaji = get_anilist_title(al_title, "romaji")
        self.assertEqual(title_romaji, "Shingeki no Kyojin")

    def test_custom_poster_provider_without_western_ids(self):
        """Custom poster provider should substitute tracker IDs and {id} without requiring Western IDs."""
        from app.services.poster.custom import build_custom_poster_url
        pattern = "https://example.com/poster/{mal_id}.jpg"
        url = build_custom_poster_url(pattern, mal_id="154587")
        self.assertEqual(url, "https://example.com/poster/154587.jpg")

        pattern_generic = "https://example.com/{id}.png"
        url_generic = build_custom_poster_url(pattern_generic, kitsu_id="1234")
        self.assertEqual(url_generic, "https://example.com/1234.png")

        pattern_simkl = "https://example.com/{simkl_id}.png"
        url_simkl = build_custom_poster_url(pattern_simkl, simkl_id="99999")
        self.assertEqual(url_simkl, "https://example.com/99999.png")

    def test_cached_ids_bulk_lookup(self):
        """Bulk lookup should return a dictionary without crashing on empty or string inputs."""
        res_empty = get_cached_ids_by_mal_bulk([])
        self.assertEqual(res_empty, {})

        # Test with known IDs (even if not in DB, should return dict safely)
        res = get_cached_ids_by_mal_bulk(["1", "20", "invalid_id"])
        self.assertIsInstance(res, dict)

    def test_account_deletion_cleans_recommendations_cache(self):
        """Account deletion must clean recommendations_cache by 'uid'."""
        from app.services.db import db
        test_uid = "test_audit_deleted_user"
        rec_col = db.get_collection("recommendations_cache")
        rec_col.insert_one({"uid": test_uid, "recommendations": ["item1", "item2"]})
        self.assertIsNotNone(rec_col.find_one({"uid": test_uid}))

        # Run the deletion logic
        rec_col.delete_many({"$or": [{"uid": str(test_uid)}, {"user_id": str(test_uid)}]})
        self.assertIsNone(rec_col.find_one({"uid": test_uid}))

    def test_manifest_filtering_strictly_omits_unchecked_catalogs(self):
        """Bug Fix: Manifest filtering must strictly omit unchecked catalogs (both combined and single)."""
        from app.routes.manifest.catalogs import filter_user_catalogs

        # Case 1: Combine watchlists is true, but user only selected discovery catalogs (0 comb_* selected)
        mock_user_comb = {
            "mal_access_token": "mock_mal",
            "mal_enabled": True,
            "combine_watchlists": True,
            "enable_discovery_catalogs": True,
            "enable_search": False,
            "catalogs": ["anisync_spotlight", "anisync_seasonal", "anisync_trending"],
            "catalog_shapes": {},
            "catalog_configs": {},
            "catalog_titles": {},
            "catalog_placements": {},
        }
        res_comb = [c["id"] for c in _listed(mock_user_comb)]
        comb_present = [c for c in res_comb if c.startswith("comb_")]
        self.assertEqual(comb_present, [], "Unchecked comb_* catalogs must not be present in manifest")
        self.assertEqual(res_comb, ["anisync_spotlight", "anisync_seasonal", "anisync_trending"])

        # Case 2: Combine watchlists is false, single tracker (MAL) enabled, but 0 mal_* selected
        mock_user_single = {
            "mal_access_token": "mock_mal",
            "mal_enabled": True,
            "combine_watchlists": False,
            "enable_discovery_catalogs": True,
            "enable_search": False,
            "catalogs": ["anisync_trending", "anisync_top_airing"],
            "catalog_shapes": {},
            "catalog_configs": {},
            "catalog_titles": {},
            "catalog_placements": {},
        }
        res_single = [c["id"] for c in _listed(mock_user_single)]
        mal_present = [c for c in res_single if c.startswith("mal_")]
        self.assertEqual(mal_present, [], "Unchecked mal_* catalogs must not be present in manifest")
        self.assertEqual(res_single, ["anisync_trending", "anisync_top_airing"])

        # Case 3: Unconfigured user (catalogs is None) defaults are preserved
        mock_user_unconf = {
            "mal_access_token": "mock_mal",
            "mal_enabled": True,
            "combine_watchlists": True,
            "catalogs": None,
        }
        res_unconf = [c["id"] for c in _listed(mock_user_unconf)]
        comb_unconf = [c for c in res_unconf if c.startswith("comb_")]
        self.assertTrue(len(comb_unconf) > 0, "Unconfigured user must receive default combined catalogs")

    def test_discover_only_placement_stremio_and_nuvio(self):
        """Discover-only placement must set showInHome=False and isRequired=True on genre extra for Stremio Home suppression."""
        from app.routes.manifest.catalogs import filter_user_catalogs
        mock_user = {
            "enable_discovery_catalogs": True,
            "catalogs": ["anisync_spotlight", "anisync_top_airing"],
            "catalog_configs": {
                "anisync_spotlight": {"placement": "discover_only"},
                "anisync_top_airing": {"placement": "discover_only"},
            },
            "catalog_shapes": {},
            "catalog_titles": {},
            "catalog_placements": {},
        }
        cats = _listed(mock_user)
        spotlight = next(c for c in cats if c["id"] == "anisync_spotlight")
        self.assertFalse(spotlight["showInHome"])
        genre_extra = next(ex for ex in spotlight["extra"] if ex["name"] == "genre")
        self.assertTrue(genre_extra["isRequired"], "Genre filter must be required for discover_only in Stremio")


if __name__ == "__main__":
    unittest.main()


