import tests  # noqa: F401  isort: skip

import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from app.routes.meta.headers import _format_status_header, build_user_status_header
from app.services.db import (
    db,
    get_user_anime_meta_status,
    save_user_anime_meta_status,
    update_user_watchlist_cache_progress,
)
from app.services.recommendations.history import fetch_user_watchlist_history
from app.services.recommendations.utils import normalize_title


class TestRecommendationsAndMetaFixes(unittest.IsolatedAsyncioTestCase):
    def tearDown(self):
        try:
            db.get_collection("user_anime_status_cache").delete_many({"uid": {"$regex": "^(test_|usr_)"}})
            db.get_collection("user_watchlist_cache").delete_many({"uid": {"$regex": "^(test_|usr_)"}})
        except Exception:
            pass

    async def test_mal_history_pagination_and_steins_gate_leak_prevention(self):
        """Regression test:
        Verify MAL watchlist fetches beyond the old 100-item limit and Steins;Gate (at position 120)
        is properly captured into watched_mal_ids and watched_titles.
        """
        mock_page_1 = [
            {"node": {"id": i, "title": f"Anime {i}", "my_list_status": {"status": "completed", "score": 8}}}
            for i in range(1, 1001)
        ]
        mock_page_2 = [
            {"node": {"id": 9253, "title": "Steins;Gate", "alternative_titles": {"en": "Steins Gate"}, "my_list_status": {"status": "completed", "score": 10}}}
        ] + [
            {"node": {"id": 1000 + j, "title": f"Anime {1000 + j}", "my_list_status": {"status": "completed", "score": 7}}}
            for j in range(1, 200)
        ]

        async def mock_get_user_anime_list(token, limit=1000, offset=0):
            if offset == 0:
                return {"data": mock_page_1, "paging": {"next": "https://api.myanimelist.net/v2/users/@me/animelist?offset=1000"}}
            elif offset == 1000:
                return {"data": mock_page_2, "paging": {}}
            return {"data": [], "paging": {}}

        user = {
            "uid": "test_user_pag",
            "mal_access_token": "valid_token",
            "mal_enabled": True,
            "recommendations_filter_watched": True,
        }

        with patch("app.services.recommendations.history.mal_api.get_user_anime_list", side_effect=mock_get_user_anime_list):
            merged_shows, watched_mal_ids, watched_anilist_ids, watched_kitsu_ids, watched_titles = (
                await fetch_user_watchlist_history(user, "test_user_pag")
            )

        # Total items fetched should be 1000 + 200 = 1200
        self.assertEqual(len(merged_shows), 1200)
        # Steins;Gate (ID 9253) must be in watched_mal_ids
        self.assertIn("9253", watched_mal_ids)
        # Steins;Gate must be in watched_titles
        self.assertIn("steins;gate", watched_titles)
        self.assertIn("steins gate", watched_titles)

    async def test_plan_to_watch_included_in_watched_filters(self):
        """Verify that shows marked Plan to Watch (status: planning) are now included
        in watched_mal_ids and watched_titles when filtering is enabled.
        """
        user = {
            "uid": "test_user_ptw",
            "mal_access_token": "valid_token",
            "mal_enabled": True,
        }

        mock_data = [
            {
                "node": {
                    "id": 18679,
                    "title": "Kill la Kill",
                    "alternative_titles": {"en": "Kill la Kill"},
                    "my_list_status": {"status": "plan_to_watch", "score": 0},
                }
            }
        ]

        with patch("app.services.recommendations.history.mal_api.get_user_anime_list", AsyncMock(return_value={"data": mock_data, "paging": {}})):
            merged_shows, watched_mal_ids, watched_anilist_ids, watched_kitsu_ids, watched_titles = (
                await fetch_user_watchlist_history(user, "test_user_ptw")
            )

        self.assertIn("18679", watched_mal_ids)
        self.assertIn("kill la kill", watched_titles)
        self.assertEqual(merged_shows["18679"]["status"], "planning")

    async def test_multi_title_and_synonym_matching(self):
        """Verify English, Romaji, and synonyms are all collected and added to watched_titles."""
        user = {
            "uid": "test_user_titles",
            "mal_access_token": "valid_token",
            "mal_enabled": True,
        }

        mock_data = [
            {
                "node": {
                    "id": 36098,
                    "title": "Kimi no Suizou wo Tabetai",
                    "alternative_titles": {
                        "en": "I Want to Eat Your Pancreas",
                        "ja": "君の膵臓をたべたい",
                        "synonyms": ["Let Me Eat Your Pancreas"],
                    },
                    "my_list_status": {"status": "completed", "score": 9},
                }
            }
        ]

        with patch("app.services.recommendations.history.mal_api.get_user_anime_list", AsyncMock(return_value={"data": mock_data, "paging": {}})):
            merged_shows, watched_mal_ids, watched_anilist_ids, watched_kitsu_ids, watched_titles = (
                await fetch_user_watchlist_history(user, "test_user_titles")
            )

        self.assertIn("kimi no suizou wo tabetai", watched_titles)
        self.assertIn("i want to eat your pancreas", watched_titles)
        self.assertIn("let me eat your pancreas", watched_titles)
        self.assertIn("君の膵臓をたべたい", watched_titles)

    def test_score_normalization(self):
        """Verify AniList 0-100 scores normalize to 0-10 and format cleanly."""
        status_100 = {"status": "completed", "progress": 12, "total_episodes": 12, "score": 85}
        hdr_100 = _format_status_header(status_100)
        self.assertEqual(hdr_100, "[Status: Completed • Progress: 12/12 Ep • Your Rating: 8.5/10]")

        status_10 = {"status": "watching", "progress": 5, "total_episodes": 12, "score": 8}
        hdr_10 = _format_status_header(status_10)
        self.assertEqual(hdr_10, "[Status: Watching • Progress: 5/12 Ep • Your Rating: 8/10]")

    def test_manifest_token_alias_resolution_and_dedicated_cache(self):
        """Verify get_user_anime_meta_status resolves manifest_token alias and checks user_anime_status_cache
        without corrupting user_watchlist_cache.
        """
        uid = "usr_alias_test_999"
        manifest_token = "mt_alias_token_888"

        mock_user = {
            "uid": uid,
            "manifest_token": manifest_token,
        }

        # Clean up test records
        try:
            db.get_collection("user_anime_status_cache").delete_many({"uid": uid})
            db.get_collection("user_watchlist_cache").delete_many({"uid": uid})
        except Exception:
            pass

        with patch("app.services.db.users.get_user", return_value=mock_user):
            # 1. Populate dedicated on-demand cache under canonical UID
            save_user_anime_meta_status(
                uid,
                status="completed",
                progress=24,
                total_episodes=24,
                score=9.5,
                mal_id="9253",
                tracker="mal",
            )

            # 2. Query using manifest_token (as sent by Stremio URL)
            status_info = get_user_anime_meta_status(manifest_token, mal_id="9253")
            self.assertIsNotNone(status_info)
            self.assertEqual(status_info["status"], "completed")
            self.assertEqual(status_info["progress"], 24)
            self.assertEqual(status_info["score"], 9.5)

            # 3. Assert user_watchlist_cache was NOT touched or corrupted
            catalog_cache = db.get_collection("user_watchlist_cache").find_one({"uid": uid})
            self.assertIsNone(catalog_cache)

        # Cleanup
        try:
            db.get_collection("user_anime_status_cache").delete_many({"uid": uid})
        except Exception:
            pass

    async def test_on_demand_tracker_fallback(self):
        """Verify build_user_status_header fetches tracker details when cache is empty and caches result."""
        uid = "usr_fallback_test_111"
        mock_user = {
            "uid": uid,
            "mal_enabled": True,
            "mal_access_token": "test_token",
        }

        try:
            db.get_collection("user_anime_status_cache").delete_many({"uid": uid})
            db.get_collection("user_watchlist_cache").delete_many({"uid": uid})
        except Exception:
            pass

        mock_mal_details = {
            "id": 9253,
            "title": "Steins;Gate",
            "num_episodes": 24,
            "my_list_status": {
                "status": "completed",
                "num_episodes_watched": 24,
                "score": 10,
            },
        }

        with patch("app.services.db.users.get_user", return_value=mock_user), \
             patch("app.services.db.get_user_anime_meta_status", return_value=None), \
             patch("app.api.mal.get_anime_details", AsyncMock(return_value=mock_mal_details)), \
             patch("app.services.db.get_or_refresh_mal_token", AsyncMock(return_value="refreshed_token")), \
             patch("app.services.db.reset_mal_error_counter"):

            hdr = await build_user_status_header(mock_user, uid, mal_id="9253", anilist_id=None, simkl_id=None)
            self.assertEqual(hdr, "[Status: Completed • Progress: 24/24 Ep • Your Rating: 10/10]")

        try:
            db.get_collection("user_anime_status_cache").delete_many({"uid": uid})
        except Exception:
            pass

    def test_cross_tracker_priority_mal_over_anilist(self):
        """Verify that when a user has multiple trackers cached with different statuses,
        MAL takes deterministic precedence over AniList and Simkl.
        """
        from unittest.mock import MagicMock
        uid = "usr_priority_test_555"
        mock_user = {"uid": uid}

        # Mock cache documents for MAL and AniList
        mal_doc = {
            "uid": uid,
            "tracker": "mal",
            "status": "completed",
            "data": [
                {
                    "node": {
                        "id": 9253,
                        "title": "Steins;Gate",
                        "num_episodes": 24,
                        "my_list_status": {"status": "completed", "num_episodes_watched": 24, "score": 10},
                    }
                }
            ],
        }
        anilist_doc = {
            "uid": uid,
            "tracker": "anilist",
            "status": "watching",
            "data": {
                "lists": [
                    {
                        "entries": [
                            {
                                "status": "CURRENT",
                                "progress": 15,
                                "score": 80,
                                "media": {"id": 9253, "idMal": 9253, "episodes": 24},
                            }
                        ]
                    }
                ]
            },
        }

        # Return documents in AniList-first order to verify sorting priority works
        mock_docs = [anilist_doc, mal_doc]

        with patch("app.services.db.users.get_user", return_value=mock_user), \
             patch("app.services.db.watchlist.db.get_collection") as mock_get_col:
            # When querying user_anime_status_cache, return None
            # When querying user_watchlist_cache, return mock_docs
            col_mock = MagicMock()
            col_mock.find_one.return_value = None
            col_mock.find.return_value = mock_docs
            mock_get_col.return_value = col_mock

            status_info = get_user_anime_meta_status(uid, mal_id="9253")
            self.assertIsNotNone(status_info)
            # MAL should win: status completed, progress 24, score 10
            self.assertEqual(status_info["status"], "completed")
            self.assertEqual(status_info["progress"], 24)
            self.assertEqual(status_info["score"], 10)

    def test_scrobble_does_not_overwrite_completed_status(self):
        """Verify that a scrobble progress update does NOT overwrite completed or dropped
        status to 'watching' in user_anime_status_cache.
        """
        uid = "usr_scrobble_guard_test"
        mock_user = {"uid": uid}

        # Clear test entries
        try:
            db.get_collection("user_anime_status_cache").delete_many({"uid": uid})
        except Exception:
            pass

        with patch("app.services.db.users.get_user", return_value=mock_user):
            # Save completed anime
            save_user_anime_meta_status(
                uid,
                status="completed",
                progress=24,
                total_episodes=24,
                score=10,
                mal_id="9253",
                tracker="mal",
            )

            # Stray scrobble arrives at episode 25 (e.g. post-credits)
            update_user_watchlist_cache_progress(uid, episode=25, mal_id="9253")

            doc = db.get_collection("user_anime_status_cache").find_one({"uid": uid, "mal_id": "9253"})
            self.assertIsNotNone(doc)
            # Status must STILL be completed, not overwritten to watching
            self.assertEqual(doc["status"], "completed")

        try:
            db.get_collection("user_anime_status_cache").delete_many({"uid": uid})
        except Exception:
            pass

    def test_save_user_anime_meta_status_multi_id_upsert(self):
        """Verify that saving when fewer IDs were initially known updates the existing doc
        instead of creating a duplicate document when new IDs are resolved.
        """
        uid = "usr_multi_id_test"
        mock_user = {"uid": uid}

        try:
            db.get_collection("user_anime_status_cache").delete_many({"uid": uid})
        except Exception:
            pass

        with patch("app.services.db.users.get_user", return_value=mock_user):
            # 1. First save only has anilist_id
            save_user_anime_meta_status(
                uid,
                status="completed",
                progress=12,
                total_episodes=12,
                score=8.5,
                anilist_id="21034",
                tracker="anilist",
            )

            # 2. Second save arrives with BOTH mal_id and anilist_id
            save_user_anime_meta_status(
                uid,
                status="completed",
                progress=12,
                total_episodes=12,
                score=9.0,
                mal_id="30831",
                anilist_id="21034",
                tracker="mal",
            )

            # Must have only 1 document in cache, not 2
            docs = list(db.get_collection("user_anime_status_cache").find({"uid": uid}))
            self.assertEqual(len(docs), 1)
            # Must preserve both IDs
            self.assertEqual(docs[0]["mal_id"], "30831")
            self.assertEqual(docs[0]["anilist_id"], "21034")
            self.assertEqual(docs[0]["score"], 9.0)

        try:
            db.get_collection("user_anime_status_cache").delete_many({"uid": uid})
        except Exception:
            pass

    def test_title_normalization_nfkc_and_spaces(self):
        """Verify NFKC Unicode normalization handles full-width characters and whitespace cleanly."""
        # Full-width characters (e.g. Japanese IME typed Roman letters)
        full_width = "Ｓｔｅｉｎｓ；Ｇａｔｅ"
        normalized = normalize_title(full_width)
        self.assertEqual(normalized, "steins;gate")

        with_spaces = "  K-On!   "
        self.assertEqual(normalize_title(with_spaces), "k-on!")

    def test_save_preserves_ids_not_in_current_save(self):
        """If a save arrives with only anilist_id, the previously-cached mal_id must be preserved."""
        uid = "usr_id_preserve_test"
        mock_user = {"uid": uid}

        with patch("app.services.db.users.get_user", return_value=mock_user):
            # First save: both IDs
            save_user_anime_meta_status(
                uid,
                status="completed",
                progress=12,
                total_episodes=12,
                score=9.0,
                mal_id="30831",
                anilist_id="21034",
                tracker="mal",
            )
            # Second save: same anime, only anilist_id resolved
            save_user_anime_meta_status(
                uid,
                status="completed",
                progress=12,
                total_episodes=12,
                score=9.0,
                anilist_id="21034",
                tracker="mal",
            )

            doc = db.get_collection("user_anime_status_cache").find_one({"uid": uid})
            self.assertIsNotNone(doc)
            self.assertEqual(doc["mal_id"], "30831", "mal_id must not be overwritten to None")
            self.assertEqual(doc["anilist_id"], "21034")


if __name__ == "__main__":
    unittest.main()
