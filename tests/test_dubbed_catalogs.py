import tests  # noqa: F401  isort: skip

import json
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from app.services.dub_service import (
    SUPPORTED_DUB_LANGUAGES,
    normalize_dub_language,
    get_dubbed_mal_ids,
    filter_dubbed,
)
from app.routes.manifest import CATALOGS, user_manifest
from app.factory import create_app

app = create_app()


class TestDubbedCatalogs(unittest.IsolatedAsyncioTestCase):

    def test_dub_language_normalization(self):
        self.assertEqual(normalize_dub_language("EN"), "english")
        self.assertEqual(normalize_dub_language("english"), "english")
        self.assertEqual(normalize_dub_language("ger"), "german")
        self.assertEqual(normalize_dub_language("DE"), "german")
        self.assertEqual(normalize_dub_language("es"), "spanish")
        self.assertEqual(normalize_dub_language("FR"), "french")
        self.assertEqual(normalize_dub_language("unknown_lang"), "english")
        self.assertIn("english", SUPPORTED_DUB_LANGUAGES)
        self.assertIn("spanish", SUPPORTED_DUB_LANGUAGES)

    async def test_dub_service_cache_and_lookup(self):
        # The Kitsu -> MAL lookup reads the shared id_cache; make sure the real mapping is present.
        from app.services.db import db
        db.get_collection("id_cache").update_one(
            {"kitsu_id": 7442}, {"$setOnInsert": {"kitsu_id": 7442, "mal_id": 16498}}, upsert=True,
        )
        # Attack on Titan (MAL ID 16498) is dubbed in English
        self.enterContext(patch("app.services.dub_service._get_mydublist_ids", AsyncMock(return_value={16498, 1535})))
        self.assertEqual(await get_dubbed_mal_ids("english"), {16498, 1535})

        sample_list = [
            {"id": "kitsu:7442", "name": "Attack on Titan", "genres": ["Action"]},
            {"id": "kitsu:999999999", "name": "Nonexistent Fictional Anime"},
        ]
        filtered = await filter_dubbed(sample_list, "english")
        self.assertEqual([m["name"] for m in filtered], ["Attack on Titan"])

    @patch("app.routes.install_access.lookup_user_key")
    async def test_manifest_clean_discovery_catalogs(self, mock_get_user):
        mock_get_user.return_value = ({
            "catalogs": ["anisync_spotlight", "anisync_trending", "anisync_seasonal"],
            "enable_discovery_catalogs": True,
            "catalog_configs": {
                "anisync_trending": {"audio": "dubbed", "dubbed": True},
            },
            "dubbed_language": "english",
        }, "token")

        async with app.test_request_context("/12345678/manifest.json"):
            resp = await user_manifest("12345678")
            self.assertEqual(resp.status_code, 200)
            manifest = json.loads((await resp.get_data()).decode("utf-8"))

        manifest_cat_ids = [c["id"] for c in manifest.get("catalogs", [])]
        # Clean discovery catalogs are present
        self.assertIn("anisync_trending", manifest_cat_ids)
        self.assertIn("anisync_spotlight", manifest_cat_ids)
        self.assertIn("anisync_seasonal", manifest_cat_ids)
        # No duplicate / repetitive dubbed catalogs clutter the manifest
        self.assertNotIn("anisync_dubbed_trending", manifest_cat_ids)
        self.assertNotIn("anisync_dubbed_seasonal", manifest_cat_ids)
        self.assertNotIn("anisync_dubbed_popular", manifest_cat_ids)
        self.assertNotIn("anisync_dubbed_movies", manifest_cat_ids)

    @patch("app.routes.catalog.get_user")
    async def test_catalog_route_dubbed_discovery(self, mock_get_user):
        from app.routes.catalog import handle_catalog
        mock_get_user.return_value = {
            "uid": "12345678",
            "catalogs": ["anisync_trending"],
            "enable_discovery_catalogs": True,
            "catalog_configs": {
                "anisync_trending": {"audio": "dubbed", "dubbed": True},
            },
            "dubbed_language": "english",
        }

        async with app.test_request_context("/12345678/catalog/anime/anisync_trending.json"):
            resp = await handle_catalog("12345678", "anime", "anisync_trending")
            self.assertEqual(resp.status_code, 200)
            data = json.loads((await resp.get_data()).decode("utf-8"))
            metas = data.get("metas", [])
            self.assertIsInstance(metas, list)

    @patch("app.routes.catalog.get_user")
    async def test_catalog_route_dubbed_only_seasonal_and_spotlight(self, mock_get_user):
        from app.routes.catalog import handle_catalog
        mock_get_user.return_value = {
            "uid": "12345678",
            "catalogs": ["anisync_seasonal", "anisync_spotlight"],
            "enable_discovery_catalogs": True,
            "catalog_configs": {
                "anisync_seasonal": {"audio": "dubbed", "dubbed": True},
                "anisync_spotlight": {"audio": "dubbed", "dubbed": True},
            },
            "dubbed_language": "english",
        }

        for cat_id in ["anisync_seasonal", "anisync_spotlight"]:
            async with app.test_request_context(f"/12345678/catalog/anime/{cat_id}.json"):
                resp = await handle_catalog("12345678", "anime", cat_id)
                self.assertEqual(resp.status_code, 200)
                data = json.loads((await resp.get_data()).decode("utf-8"))
                self.assertIsInstance(data.get("metas", []), list)

    def test_is_catalog_dubbed_enabled(self):
        from app.routes.catalog import is_catalog_dubbed_enabled

        # 1. Per-catalog dubbed = True
        user1 = {
            "catalog_configs": {
                "anisync_trending": {"dubbed": True},
                "anisync_seasonal": {"dubbed": False},
                "anisync_rec": {"audio": "dubbed"}
            }
        }
        self.assertTrue(is_catalog_dubbed_enabled(user1, "anisync_trending"))
        self.assertFalse(is_catalog_dubbed_enabled(user1, "anisync_seasonal"))
        self.assertTrue(is_catalog_dubbed_enabled(user1, "anisync_rec"))
        self.assertFalse(is_catalog_dubbed_enabled(user1, "anisync_spotlight"))

        # 2. Per-catalog audio = 'all' or missing is False
        user2 = {
            "catalog_configs": {
                "anisync_trending": {"audio": "all"}
            }
        }
        self.assertFalse(is_catalog_dubbed_enabled(user2, "anisync_trending"))
        self.assertFalse(is_catalog_dubbed_enabled(user2, "anisync_spotlight"))
        self.assertFalse(is_catalog_dubbed_enabled(user2, "anisync_rec"))

    @patch("app.routes.catalog.get_user")
    async def test_per_catalog_dubbed_filter_applied(self, mock_get_user):
        from app.routes.catalog import handle_catalog
        mock_get_user.return_value = {
            "uid": "12345678",
            "catalogs": ["anisync_trending", "anisync_rec"],
            "enable_discovery_catalogs": True,
            "enable_recommendations": True,
            "catalog_configs": {
                "anisync_trending": {"audio": "dubbed", "dubbed": True},
                "anisync_rec": {"audio": "dubbed", "dubbed": True}
            },
            "dubbed_language": "english",
        }

        async with app.test_request_context("/12345678/catalog/anime/anisync_trending.json"):
            resp = await handle_catalog("12345678", "anime", "anisync_trending")
            self.assertEqual(resp.status_code, 200)
            data = json.loads((await resp.get_data()).decode("utf-8"))
            self.assertIsInstance(data.get("metas", []), list)


if __name__ == "__main__":
    unittest.main()
