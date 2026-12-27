import tests  # noqa: F401  isort: skip

import unittest
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, Mock, patch

from quart import Quart

from app.api import kitsu as kitsu_api
from app.routes.catalog import formatting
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


class TestKitsuAdultFlag(unittest.IsolatedAsyncioTestCase):
    async def test_kitsu_nsfw_without_r18_treated_as_adult_and_hidden(self):
        from app.routes.catalog.watchlist import kitsu as kitsu_wl
        from app.services.recommendations.history import _kitsu_show

        self.assertIn("nsfw", kitsu_api.ANIME_FIELDS)
        show = _kitsu_show(
            {"kitsu_id": "77", "status": "completed", "anime": {"canonicalTitle": "Spicy", "ageRating": "R", "nsfw": True}},
            "english",
        )
        self.assertTrue(show["is_adult"])

        app = Quart(__name__)
        user = {
            "uid": "u_a17",
            "kitsu_link_id": "link-1",
            "kitsu_enabled": True,
            "hide_nsfw": True,
            "catalogs": ["kitsu_favourites"],
        }
        entries = [
            {"kitsu_id": "77", "anime": {"canonicalTitle": "Spicy", "ageRating": "R", "nsfw": True}},
            {"kitsu_id": "78", "anime": {"canonicalTitle": "Safe", "ageRating": "PG", "nsfw": False}},
        ]
        library = Mock(entries=entries)
        with (
            patch.object(kitsu_wl, "active_kitsu_link", return_value="link-1"),
            patch.object(kitsu_wl, "get_cached_kitsu_favorites", AsyncMock(return_value=library)),
            patch.object(kitsu_wl, "kitsu_link_is_current", return_value=True),
            patch.object(kitsu_wl, "apply_catalog_dub_filter", AsyncMock(side_effect=lambda m, *a, **k: m)),
            patch.object(kitsu_wl, "format_catalog_metas_async", AsyncMock(side_effect=lambda m, *a, **k: m)),
        ):
            async with app.test_request_context("/u_a17/catalog/anime/kitsu_favourites.json"):
                resp = await kitsu_wl.handle_kitsu_catalog(
                    user, "u_a17", "anime", "kitsu_favourites", {},
                )
        metas = (await resp.get_json())["metas"]
        self.assertEqual([m["id"] for m in metas], ["kitsu:78"])
