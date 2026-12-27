import tests  # noqa: F401  isort: skip

import unittest
from unittest.mock import patch

import app.routes.manifest as mf_pkg
from app.routes.manifest.catalogs import (
    CATALOGS,
    REC_CATALOG_IDS,
    DISCOVERY_CATALOG_IDS,
    filter_user_catalogs,
    get_configured_catalog,
)
from app.routes.manifest.builder import (
    MANIFEST,
    build_base_manifest,
    build_user_manifest,
)


class TestManifestSubpackage(unittest.TestCase):
    def test_reexports(self):
        expected_symbols = [
            "manifest_bp",
            "CATALOGS",
            "MANIFEST",
            "save_logo_to_path",
            "logo_png",
            "serve_asset",
            "logo_svg",
            "base_manifest",
            "user_manifest",
            "filter_user_catalogs",
            "build_base_manifest",
            "build_user_manifest",
        ]
        for sym in expected_symbols:
            self.assertTrue(hasattr(mf_pkg, sym), f"Missing {sym} on app.routes.manifest")

    def test_build_base_manifest(self):
        base = build_base_manifest()
        self.assertEqual(base["catalogs"], [])
        self.assertEqual(base["resources"], ["subtitles"])
        self.assertTrue(base["behaviorHints"]["configurable"])
        self.assertTrue(base["behaviorHints"]["configurationRequired"])

    def test_build_user_manifest_none_user(self):
        manifest = build_user_manifest("invalid_user", None)
        self.assertEqual(manifest["catalogs"], [])
        self.assertTrue(manifest["behaviorHints"]["configurationRequired"])

    def test_build_user_manifest_guest(self):
        guest_user = {"is_guest": True}
        manifest = build_user_manifest("guest_123", guest_user)
        # Guests should have discovery & search catalogs, but no watchlist catalogs
        cat_ids = [c["id"] for c in manifest["catalogs"]]
        self.assertIn("anisync_trending", cat_ids)
        self.assertIn("anisync_search", cat_ids)
        for cid in cat_ids:
            self.assertFalse(cid.startswith(("mal_", "anilist_", "simkl_", "comb_")))

    def test_get_configured_catalog_shape_and_title(self):
        cat = {"type": "anime", "id": "anisync_trending", "name": "Trending"}
        cfg = {"anisync_trending": {"shape": "landscape", "title": "What's Hot", "placement": "discover_only"}}
        configured = get_configured_catalog(cat, cfg, {}, {}, {})
        self.assertEqual(configured["posterShape"], "landscape")
        self.assertEqual(configured["name"], "What's Hot")
        self.assertFalse(configured["showInHome"])

    def test_filter_user_catalogs_custom_selection(self):
        user = {
            "enable_catalogs": True,
            "enable_discovery_catalogs": True,
            "enable_search": True,
            "enable_recommendations": False,
            "catalogs": ["anisync_trending", "anisync_search"],
        }
        active = filter_user_catalogs(user)
        cat_ids = [c["id"] for c in active]
        self.assertIn("anisync_trending", cat_ids)
        self.assertIn("anisync_search", cat_ids)
        self.assertNotIn("anisync_rec", cat_ids)

    def test_filter_user_catalogs_tracker_filtering(self):
        # User only has MyAnimeList enabled
        user = {
            "mal_access_token": "token123",
            "mal_enabled": True,
            "anilist_token": None,
            "combine_watchlists": False,
        }
        active = filter_user_catalogs(user)
        cat_ids = [c["id"] for c in active]
        self.assertIn("mal_watching", cat_ids)
        self.assertNotIn("anilist_watching", cat_ids)
        self.assertNotIn("comb_watching", cat_ids)


if __name__ == "__main__":
    unittest.main()
