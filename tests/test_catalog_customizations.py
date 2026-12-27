import tests  # noqa: F401  isort: skip

import unittest
from unittest.mock import patch, MagicMock
import json

from tests.phase6a_test_support import isolated_configure_save

from app.routes.manifest import user_manifest
from app.routes.catalog import get_catalog_sorting, is_catalog_shuffle_enabled

from app.factory import create_app
app = create_app()

class TestCatalogCustomizations(unittest.IsolatedAsyncioTestCase):

    @patch("app.routes.install_access.lookup_user_key")
    async def test_manifest_customizations(self, mock_user):
        mock_user.return_value = ({
            "enable_recommendations": False,
            "enable_discovery_catalogs": True,
            "mal_access_token": "valid_mal_token",
            "catalogs": ["mal_watching", "anisync_spotlight", "anisync_trending"],
            "catalog_shapes": {
                "mal_watching": "landscape",
                "anisync_spotlight": "poster"
            },
            "catalog_titles": {
                "mal_watching": "Currently Binging Anime",
                "anisync_spotlight": "Curated Spotlight"
            },
            "catalog_placements": {
                "anisync_trending": "discover_only"
            }
        }, "token")

        async with app.test_request_context("/12345678/manifest.json"):
            resp = await user_manifest("12345678")
            self.assertEqual(resp.status_code, 200)
            manifest_data = json.loads((await resp.get_data()).decode("utf-8"))

        catalogs_by_id = {c["id"]: c for c in manifest_data.get("catalogs", [])}

        # Check mal_watching: custom title and landscape shape
        self.assertIn("mal_watching", catalogs_by_id)
        self.assertEqual(catalogs_by_id["mal_watching"]["name"], "Currently Binging Anime")
        self.assertEqual(catalogs_by_id["mal_watching"]["posterShape"], "landscape")
        self.assertIs(catalogs_by_id["mal_watching"]["showInHome"], True)

        # Check anisync_spotlight: custom title and poster shape
        self.assertIn("anisync_spotlight", catalogs_by_id)
        self.assertEqual(catalogs_by_id["anisync_spotlight"]["name"], "Curated Spotlight")
        self.assertEqual(catalogs_by_id["anisync_spotlight"]["posterShape"], "poster")

        # Check anisync_trending: discover_only placement sets showInHome: False
        self.assertIn("anisync_trending", catalogs_by_id)
        self.assertFalse(catalogs_by_id["anisync_trending"]["showInHome"])

    def test_catalog_sorting_helper(self):
        user = {
            "custom_sort_enabled": False,
            "catalog_sorts": {
                "mal_watching": {"by": "score", "order": "desc"},
                "anisync_spotlight": {"by": "title", "order": "asc"}
            }
        }
        # Explicit per-catalog sort overrides legacy custom_sort_enabled
        enabled, sort_by, sort_order = get_catalog_sorting(user, "mal_watching", "watching")
        self.assertTrue(enabled)
        self.assertEqual(sort_by, "score")
        self.assertEqual(sort_order, "desc")

        enabled, sort_by, sort_order = get_catalog_sorting(user, "anisync_spotlight", None)
        self.assertTrue(enabled)
        self.assertEqual(sort_by, "title")
        self.assertEqual(sort_order, "asc")

        # Default fallback
        enabled, sort_by, sort_order = get_catalog_sorting(user, "other_cat", "watching")
        self.assertFalse(enabled)
        self.assertEqual(sort_by, "default")
        self.assertEqual(sort_order, "desc")

    def test_catalog_shuffle_helper(self):
        user = {
            "shuffle_discovery_catalogs": False,
            "catalog_shuffles": {
                "anisync_spotlight": True,
                "mal_watching": False
            }
        }
        self.assertTrue(is_catalog_shuffle_enabled(user, "anisync_spotlight"))
        self.assertFalse(is_catalog_shuffle_enabled(user, "mal_watching"))
        self.assertFalse(is_catalog_shuffle_enabled(user, "other_catalog"))

        # Legacy global fallback for discovery catalogs
        user_legacy = {
            "shuffle_discovery_catalogs": True
        }
        self.assertTrue(is_catalog_shuffle_enabled(user_legacy, "anisync_trending"))
        self.assertFalse(is_catalog_shuffle_enabled(user_legacy, "mal_watching"))

    @patch("app.routes.ui.sync_user_profiles_task")
    @patch("app.routes.ui.get_user")
    async def test_configure_saving(self, mock_get, mock_sync):
        mock_user = {
            "uid": "12345678",
            "catalogs": ["mal_watching"],
            "catalog_shapes": {},
            "catalog_titles": {},
            "catalog_placements": {},
            "catalog_sorts": {},
            "catalog_shuffles": {},
            "catalog_configs": {}
        }
        mock_get.return_value = mock_user

        configs_payload = {
            "mal_watching": {
                "shape": "landscape",
                "title": "Currently Binging",
                "placement": "discover_only",
                "sort_by": "score",
                "sort_order": "asc",
                "shuffle": True
            }
        }
        form_data = {
            "catalog_configs": json.dumps(configs_payload),
            "sorted_catalogs": "mal_watching"
        }

        async with app.test_request_context("/configure", method="POST", form=form_data, headers={"Accept": "application/json"}):
            from quart import session
            session["user"] = {"uid": "12345678", "username": "TestUser"}
            from app.routes.ui import configure
            with isolated_configure_save(mock_user) as saved, \
                    patch("app.routes.ui.routes.can_edit_settings", return_value=True):
                resp = await configure()
            status = getattr(resp, "status_code", 200)
            self.assertIn(status, [200, 302])

            self.assertEqual(len(saved.writes), 1)
            saved_user = saved.writes[0][1]["$set"]
            cfg = saved_user["catalog_configs"]["mal_watching"]
            self.assertEqual(cfg["shape"], "landscape")
            self.assertEqual(cfg["title"], "Currently Binging")
            self.assertEqual(cfg["placement"], "discover_only")
            self.assertEqual((cfg["sort_by"], cfg["sort_order"]), ("score", "asc"))
            self.assertTrue(cfg["shuffle"])
            for old in ("catalog_shapes", "catalog_titles", "catalog_placements", "catalog_sorts", "catalog_shuffles"):
                self.assertFalse(saved_user.get(old), f"{old} must no longer be written")
            self.assertIn("mal_watching", saved_user["catalog_configs"])

if __name__ == "__main__":
    unittest.main()
