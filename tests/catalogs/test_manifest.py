import tests  # noqa: F401  isort: skip

import unittest

import app.routes.manifest as mf_pkg
from app.routes.manifest.builder import MANIFEST, build_base_manifest, build_user_manifest
from app.routes.manifest.catalogs import (
    CATALOGS,
    DISCOVERY_CATALOG_IDS,
    REC_CATALOG_IDS,
    filter_user_catalogs,
    get_configured_catalog,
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


def _listed(user):
    """Catalogs from the user's settings, without the always-on show-page link catalogs."""
    from app.routes.manifest.catalogs import SHOW_PAGE_CATALOG_IDS
    from app.routes.manifest.catalogs import filter_user_catalogs as _filter

    return [cat for cat in _filter(user) if cat["id"] not in SHOW_PAGE_CATALOG_IDS]


class TestManifestCatalogs(unittest.TestCase):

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
