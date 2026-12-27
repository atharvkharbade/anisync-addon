import tests  # noqa: F401  isort: skip

import unittest
from unittest.mock import MagicMock, patch
import time
from datetime import UTC, datetime, timedelta

import app.services.db as db_pkg
from app.services.db.connection import client, db, users_collection, id_cache_collection, jikan_cache_collection
from app.services.db.users import get_user, find_user_by_mal_id, find_user_by_anilist_id, find_user_by_simkl_id, store_user
from app.services.db.tokens import (
    is_anilist_in_cooldown,
    reset_anilist_error_counter,
    handle_invalid_anilist_token,
    reset_mal_error_counter,
    handle_invalid_mal_token,
    reset_simkl_error_counter,
    handle_invalid_simkl_token,
)
from app.services.db.watchlist import (
    invalidate_user_watchlist_cache,
    get_user_watch_progress,
    get_user_anime_meta_status,
    update_user_watchlist_cache_progress,
)
from app.services.db.ids import (
    get_cached_ids,
    get_cached_ids_by_mal,
    get_cached_ids_by_mal_bulk,
    get_cached_ids_by_anilist,
    get_cached_ids_by_simkl,
    cache_ids,
)
from app.services.db.media import (
    JIKAN_CACHE_TTL_HOURS,
    get_jikan_filler_cache,
    set_jikan_filler_cache,
    get_cached_anilist_media,
    cache_anilist_media,
    get_al_cover,
)


class TestDBSubpackage(unittest.TestCase):
    def test_reexports(self):
        """Verify all essential symbols are exported from app.services.db."""
        symbols = [
            "client", "db", "users_collection", "id_cache_collection", "jikan_cache_collection",
            "get_user", "find_user_by_mal_id", "find_user_by_anilist_id", "find_user_by_simkl_id", "store_user",
            "is_anilist_in_cooldown", "reset_anilist_error_counter", "handle_invalid_anilist_token",
            "get_or_refresh_mal_token", "reset_mal_error_counter", "handle_invalid_mal_token",
            "reset_simkl_error_counter", "handle_invalid_simkl_token",
            "invalidate_user_watchlist_cache", "get_user_watch_progress", "get_user_anime_meta_status",
            "update_user_watchlist_cache_progress",
            "get_cached_ids", "get_cached_ids_by_mal", "get_cached_ids_by_mal_bulk",
            "get_cached_ids_by_anilist", "get_cached_ids_by_simkl", "cache_ids",
            "JIKAN_CACHE_TTL_HOURS", "get_jikan_filler_cache", "set_jikan_filler_cache",
            "get_cached_anilist_media", "cache_anilist_media", "get_al_cover",
        ]
        for sym in symbols:
            self.assertTrue(hasattr(db_pkg, sym), f"Missing symbol {sym} on app.services.db")

    def test_is_anilist_in_cooldown(self):
        # No error timestamp -> False
        self.assertFalse(is_anilist_in_cooldown({}))
        
        # Recent error timestamp (10 seconds ago) -> True
        self.assertTrue(is_anilist_in_cooldown({"anilist_last_auth_error_at": time.time() - 10}))
        
        # Old error timestamp (3 hours ago) -> False
        self.assertFalse(is_anilist_in_cooldown({"anilist_last_auth_error_at": time.time() - 10800}))

    @patch("app.services.db.watchlist.db")
    def test_get_user_watch_progress(self, mock_db):
        mock_col = MagicMock()
        mock_db.get_collection.return_value = mock_col
        mock_col.find.return_value = [
            {
                "tracker": "mal",
                "data": [
                    {"node": {"id": 12345, "my_list_status": {"num_episodes_watched": 12}}},
                ],
            }
        ]
        prog = get_user_watch_progress("test_uid", mal_id="12345")
        self.assertEqual(prog, 12)

    @patch("app.services.db.watchlist.db")
    def test_get_user_anime_meta_status(self, mock_db):
        mock_col = MagicMock()
        mock_db.get_collection.return_value = mock_col
        mock_col.find.return_value = [
            {
                "tracker": "mal",
                "data": [
                    {
                        "node": {
                            "id": 12345,
                            "num_episodes": 24,
                            "my_list_status": {
                                "status": "watching",
                                "num_episodes_watched": 12,
                                "score": 9,
                            },
                        }
                    },
                ],
            }
        ]
        status = get_user_anime_meta_status("test_uid", mal_id="12345")
        self.assertIsNotNone(status)
        self.assertEqual(status["status"], "watching")
        self.assertEqual(status["progress"], 12)
        self.assertEqual(status["total_episodes"], 24)
        self.assertEqual(status["score"], 9)

    @patch("app.services.db.ids.id_cache_collection")
    def test_get_cached_ids(self, mock_col):
        mock_col.find_one.return_value = {"kitsu_id": 100, "mal_id": "200"}
        res = get_cached_ids("kitsu:100")
        mock_col.find_one.assert_called_with({"kitsu_id": 100})
        self.assertEqual(res["mal_id"], "200")

    @patch("app.services.db.media.jikan_cache_collection")
    def test_jikan_filler_cache(self, mock_col):
        # Non-existent
        mock_col.find_one.return_value = None
        self.assertIsNone(get_jikan_filler_cache("123", 1))

        # Fresh cache
        mock_col.find_one.return_value = {
            "mal_id": "123",
            "episode": 1,
            "filler": True,
            "cached_at": datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=1),
        }
        self.assertTrue(get_jikan_filler_cache("123", 1))

        # Expired cache (> 168 hours)
        mock_col.find_one.return_value = {
            "mal_id": "123",
            "episode": 1,
            "filler": True,
            "cached_at": datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=200),
        }
        self.assertIsNone(get_jikan_filler_cache("123", 1))


if __name__ == "__main__":
    unittest.main()
