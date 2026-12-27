import tests  # noqa: F401  isort: skip

import unittest
from unittest.mock import AsyncMock, Mock, patch

from app.api import anilist as anilist_api
from app.routes.catalog.sorting.content_filters import excluded_by_user


class TestRecommendationsCache(unittest.IsolatedAsyncioTestCase):
    async def test_popular_fallbacks_store_tags_and_filter_hidden_tag(self):
        from app.services.recommendations import cache as rec_cache

        saved = []
        media = {
            "id": 1234,
            "idMal": 5678,
            "status": "FINISHED",
            "format": "TV",
            "duration": 24,
            "episodes": 12,
            "averageScore": 82,
            "genres": ["Action", "Fantasy"],
            "tags": [{"name": "Isekai", "rank": 90}, {"name": "Minor", "rank": 20}],
            "isAdult": False,
            "popularity": 50000,
            "startDate": {"year": 2024},
            "title": {"english": "Another World", "romaji": "Isekai Show"},
            "coverImage": {"large": "https://img.example/1.jpg"},
            "bannerImage": None,
            "description": "Test",
        }
        with (
            patch.object(anilist_api, "_gql", AsyncMock(return_value={"data": {"Page": {"media": [media]}}})),
            patch.object(rec_cache, "_save_popular_pool", side_effect=lambda items: saved.extend(items)),
        ):
            await rec_cache.update_popular_fallbacks_cache()

        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]["tags"], ["Isekai"])
        self.assertTrue(excluded_by_user(saved[0], {"excluded_tags": ["Isekai"]}))
        self.assertFalse(excluded_by_user(saved[0], {"excluded_tags": ["Mecha"]}))

    def test_manifest_survives_pymongo_error_in_background_trigger(self):
        from pymongo.errors import PyMongoError

        from app.routes.manifest.builder import build_user_manifest
        from app.services.recommendations import cache as rec_cache

        user = {
            "uid": "u_a18",
            "enable_recommendations": True,
            "enable_catalogs": True,
            "tracking_events_enabled": True,
        }
        bad_col = Mock()
        bad_col.find_one.side_effect = PyMongoError("mongo blip")
        with (
            patch.object(rec_cache, "get_user", return_value=user),
            patch.object(rec_cache, "recommendations_cache_collection", bad_col),
            patch("app.routes.manifest.builder.filter_user_catalogs", return_value=[]),
        ):
            manifest = build_user_manifest("u_a18", user)
        self.assertEqual(manifest["id"], "com.anisync.stremio")
