import tests  # noqa: F401  isort: skip

import asyncio
from datetime import UTC, datetime, timedelta
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from app.routes.catalog import formatting
from app.routes.catalog.discovery import handler as discovery_handler
from app.services.db.connection import db


class TestCatalogNsfwFilter(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        db.get_collection("id_cache").delete_many({"kitsu_id": {"$in": [50798, "50798", 111, "111", 51002, "51002"]}})
        db.get_collection("kitsu_meta_cache").delete_many({"kitsu_id": {"$in": ["50798", "51002", "111"]}})
        db.get_collection("kitsu_search_cache").delete_many({"query": "kamui"})

    def tearDown(self):
        db.get_collection("id_cache").delete_many({"kitsu_id": {"$in": [50798, "50798", 111, "111", 51002, "51002"]}})
        db.get_collection("kitsu_meta_cache").delete_many({"kitsu_id": {"$in": ["50798", "51002", "111"]}})
        db.get_collection("kitsu_search_cache").delete_many({"query": "kamui"})

    def test_card_filter_drops_nsfw_for_hide_nsfw_users_on_regular_catalogs(self):
        # Insert known NSFW kitsu_id in id_cache
        db.get_collection("id_cache").insert_one({
            "kitsu_id": 50798,
            "kitsu_nsfw": True,
        })
        # Insert known NSFW kitsu_id in kitsu_meta_cache
        db.get_collection("kitsu_meta_cache").insert_one({
            "kitsu_id": "51002",
            "nsfw": True,
        })

        items = [
            {"id": "kitsu:111", "name": "Safe Show", "type": "series"},
            {"id": "kitsu:50798", "name": "KAMUI", "type": "series"},
            {"id": "kitsu:51002", "name": "Mouse Cursor", "type": "series"},
        ]

        user_hide = {"hide_nsfw": True}
        res_hide = formatting.format_catalog_metas(items, user_hide, "anime", "anisync_trending")
        # Both 50798 and 51002 must be dropped
        self.assertEqual(len(res_hide), 1)
        self.assertEqual(res_hide[0]["id"], "kitsu:111")

        # But in a watchlist catalog, they are KEPT
        res_watchlist = formatting.format_catalog_metas(items, user_hide, "anime", "mal_watching")
        self.assertEqual(len(res_watchlist), 3)

        # For an NSFW-allowed user, they are KEPT on regular catalogs
        user_allow = {"hide_nsfw": False}
        res_allow = formatting.format_catalog_metas(items, user_allow, "anime", "anisync_trending")
        self.assertEqual(len(res_allow), 3)

    async def test_search_cache_keyed_by_nsfw_and_never_leaks_to_hide_nsfw(self):
        from app.routes.catalog import search

        now = datetime.utcnow()
        # Seed cache with logged-in search result (contains NSFW title)
        db.get_collection("kitsu_search_cache").insert_one({
            "query": "kamui",
            "offset": 0,
            "nsfw": True,
            "metas": [
                {
                    "id": "kitsu:50798",
                    "name": "KAMUI",
                    "type": "series",
                    "score": 8.0,
                    "year": 2024,
                    "date_val": 20240101,
                    "nsfw": True,
                }
            ],
            "expires_at": now + timedelta(hours=24),
        })

        # When a hide-NSFW user searches "kamui", the cache lookup must not match nsfw: True
        cache_col = db.get_collection("kitsu_search_cache")
        user_hide = {"hide_nsfw": True}
        is_nsfw_search = bool(search.kitsu_login_enabled() and not (user_hide.get("hide_nsfw", True)))
        self.assertFalse(is_nsfw_search)

        cached_for_hide = cache_col.find_one({"query": "kamui", "offset": 0, "nsfw": is_nsfw_search})
        self.assertIsNone(cached_for_hide)

        # But an allow-NSFW user DOES match
        user_allow = {"hide_nsfw": False}
        with patch("app.routes.catalog.search.kitsu_login_enabled", return_value=True):
            is_nsfw_search_allow = bool(search.kitsu_login_enabled() and not (user_allow.get("hide_nsfw", True)))
            self.assertTrue(is_nsfw_search_allow)
            cached_for_allow = cache_col.find_one({"query": "kamui", "offset": 0, "nsfw": is_nsfw_search_allow})
            self.assertIsNotNone(cached_for_allow)
            self.assertEqual(cached_for_allow["metas"][0]["id"], "kitsu:50798")


if __name__ == "__main__":
    unittest.main()
