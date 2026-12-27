import tests  # noqa: F401  isort: skip

import unittest
from base64 import b64encode
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch
from zlib import compress

from app.api.kitsu import LibraryResult
from app.routes.meta.headers import _format_status_header
from app.services.db import db
from app.services.db import playback_grants as state
from app.services.recommendations import history, playback_history
from app.services.recommendations.history import fetch_user_watchlist_history
from app.services.recommendations.utils import normalize_title


class HistoryTest(unittest.IsolatedAsyncioTestCase):
    async def test_cross_tracker_merge_and_partial_library(self):
        database = MagicMock()
        database.fribb_mappings.find.return_value = [{"kitsu_id": 30, "mal_id": "10", "anilist_id": "20"}]
        database.get_collection.return_value.find.return_value = []
        mal = {
            "data": [
                {
                    "node": {"id": 10, "title": "Anime", "num_episodes": 12},
                    "list_status": {
                        "status": "completed",
                        "updated_at": "2025-01-02T00:00:00Z",
                        "finish_date": "2025-01-01",
                        "num_episodes_watched": 12,
                        "num_times_rewatched": 1,
                    },
                }
            ]
        }
        anilist = {
            "lists": [
                {
                    "entries": [
                        {
                            "media": {"id": 20, "idMal": 10},
                            "status": "COMPLETED",
                            "score": 3,
                            "recommendationScore": 3,
                            "completedAt": {"year": 2025, "month": None},
                        }
                    ]
                }
            ]
        }
        kitsu = LibraryResult(
            [
                {
                    "kitsu_id": "30",
                    "status": "planned",
                    "ratingTwenty": 10,
                    "progressedAt": "2025-02-02T00:00:00Z",
                    "reconsumeCount": 2,
                    "anime": {"episodeCount": 12},
                }
            ],
            complete=False,
        )
        user = {
            "mal_access_token": "mal",
            "anilist_token": "al",
            "anilist_id": "1",
            "kitsu_link_id": "link",
            "kitsu_user_id": "1",
        }
        with (
            patch.object(history, "db", database),
            patch.object(history.mal_api, "get_user_anime_list", AsyncMock(return_value=mal)),
            patch.object(history.anilist_api, "get_user_anime_list", AsyncMock(return_value=anilist)),
            patch.object(history, "get_kitsu_grant", return_value={"link_id": "link"}),
            patch.object(history, "call_with_kitsu_token", AsyncMock(return_value=kitsu)),
        ):
            shows, watched_mal, watched_anilist, watched_kitsu, titles = await history.fetch_user_watchlist_history(
                user, "uid"
            )
        self.assertFalse(shows.complete)
        self.assertEqual((watched_mal, watched_anilist, watched_kitsu), ({"10"}, {"20"}, {"30"}))
        self.assertEqual(len(shows), 1)
        self.assertIn("anime", titles)
        self.assertEqual(shows["10"]["completed_at"], datetime(2025, 1, 1, tzinfo=UTC))
        self.assertEqual(shows["10"]["updated_at"], datetime(2025, 2, 2, tzinfo=UTC))
        self.assertEqual((shows["10"]["rating"], shows["10"]["progress"], shows["10"]["repeat"]), (5, 12, 2))

    def test_simkl_unknown_date_and_rewatch_are_unknown(self):
        show = history._simkl_show(
            {
                "anime": {"title": "A", "ids": {"simkl": 1}},
                "watched_episodes_count": 0,
                "total_episodes_count": 12,
                "list": "dropped",
            }
        )
        self.assertEqual(show["progress"], 0)
        self.assertEqual(show["episodes"], 12)
        for field in ("updated_at", "completed_at", "repeat"):
            self.assertIsNone(show[field])


NOW = 1700000000000


class HistoryTests(unittest.IsolatedAsyncioTestCase):
    def test_anime_mapping_and_status_keeps_removed_and_temp_playback(self):
        database = MagicMock()
        database.get_collection.return_value.find.side_effect = [
            [{"imdb_id": "tt3", "kitsu_id": 7}, {"imdb_id": "tt4", "kitsu_id": 8}, {"imdb_id": "tt4", "kitsu_id": 9}],
            [{"imdb_id": "tt3", "kitsu_id": 7, "mal_id": "70"}],
            [],  # no season entries for the ambiguous tt4
        ]
        with patch.object(playback_history, "db", database):
            result = playback_history.stremio_rows([
                {"_id": "kitsu:1", "type": "series", "state": {"flaggedWatched": 1, "lastWatched": NOW}},
                {"_id": "mal:2", "type": "movie", "state": {"timeWatched": 9, "duration": 10}},
                {"_id": "tt3", "type": "series", "_mtime": "2023-11-14T22:13:20Z"},
                {"_id": "tt4", "type": "series"},
                {"_id": "tt5", "type": "movie"},
                {"_id": "kitsu:11", "type": "movie", "state": {"timesWatched": 4}, "removed": True},
                {"_id": "kitsu:12", "type": "movie", "state": {"timesWatched": 4}, "temp": True},
                {"_id": "kitsu:13", "type": "movie", "state": {}, "removed": True},
            ])
        self.assertTrue(result.complete)
        # kitsu:1 was marked watched as a whole show.
        self.assertEqual([r["status"] for r in result.rows], ["completed", "completed", "planning", "completed", "completed"])
        self.assertEqual(result.rows[0]["updated_at"], result.rows[2]["updated_at"])
        self.assertEqual(result.rows[2]["mal_id"], "70")
        self.assertTrue(all(row["rating"] == 0 and row["playback_only"] for row in result.rows))

    def test_stremio_requires_set_bits_and_falls_back_to_video_and_progress(self):
        marked = b64encode(compress(b"\0\x80")).decode()
        empty = b64encode(compress(b"\0\0")).decode()
        result = playback_history.stremio_rows([
            {"_id": "kitsu:244", "type": "series", "removed": True, "temp": True, "state": {"watched": f"kitsu:244:16:16:{marked}"}},
            {"_id": "kitsu:2", "type": "series", "state": {"watched": f"kitsu:2:1:1:{empty}"}},
            {"_id": "kitsu:3", "type": "series", "temp": True, "state": {"watched": "broken", "video_id": "kitsu:3:2"}},
            {"_id": "kitsu:4", "type": "movie", "removed": True, "state": {"timeWatched": 100, "duration": 100}},
            {"_id": "mf-local", "type": "series", "state": {"video_id": "kitsu:5:1", "timesWatched": 1}},
        ])
        self.assertEqual([(row["kitsu_id"], row["status"]) for row in result.rows], [
            ("244", "watching"), ("2", "planning"), ("3", "watching"), ("4", "completed"),
        ])

    def test_tmdb_requires_unambiguous_anime_mapping(self):
        database = MagicMock()
        database.get_collection.return_value.find.side_effect = [
            # Series resolve through tmdb_tv_id only (movie and TV ids are separate namespaces).
            [{"tmdb_tv_id": "123", "kitsu_id": 7}, {"tmdb_tv_id": "789", "kitsu_id": 9}],
            [{"tmdb_tv_id": 123, "kitsu_id": 7, "mal_id": "70"}, {"tmdb_tv_id": "789", "kitsu_id": 8}],
            [],  # 789 names no TVDB season, so it stays ambiguous
        ]
        with patch.object(playback_history, "db", database):
            result = playback_history.stremio_rows([
                {"_id": f"tmdb:{key}", "type": "series", "temp": True, "state": {"video_id": f"tmdb:{key}:1:1"}}
                for key in (123, 456, 789)
            ])
        self.assertEqual([(row["kitsu_id"], row["mal_id"]) for row in result.rows], [("7", "70")])

    def test_tracker_wins_even_when_playback_row_arrives_first(self):
        date = datetime.now(UTC)
        for reverse in (False, True):
            tracker = history._show(
                "Tracker", (), {"mal_id": "10"}, "dropped", 3, updated_at=date - timedelta(days=2), progress=3,
            )
            player = history._show(
                "Playback", (), {"mal_id": "10", "kitsu_id": "8"}, "completed", None, updated_at=date, playback_only=True,
            )
            target = history.HistoryShows()
            rows = [player, tracker] if reverse else [tracker, player]
            with patch.object(history, "_mapping_index", return_value={}):
                history._merge_rows(rows, target)
            result = target["10"]
            self.assertEqual((result["status"], result["rating"], result["progress"]), ("dropped", 3, 3))
            self.assertEqual(result["updated_at"], date - timedelta(days=2))
            self.assertEqual(result["kitsu_id"], "8")
            self.assertNotIn("playback_only", result)

    async def test_partial_source_marks_merged_history_incomplete(self):
        rows = playback_history.stremio_rows([{"_id": "anilist:9", "type": "anime"}]).rows
        with (
            patch.object(history, "_mapping_index", return_value={}),
            patch.object(playback_history, "fetch", AsyncMock(side_effect=[
                playback_history.PlaybackHistory(rows, False), playback_history.PlaybackHistory([]),
            ])),
        ):
            result, _, anilist, _, _ = await history.fetch_user_watchlist_history({"uid": "only-stremio"}, "only-stremio")
        self.assertFalse(result.complete)
        self.assertEqual(anilist, {"9"})

    async def test_cache_publish_is_scoped_and_revalidates_grant(self):
        snapshot = playback_history.PlaybackHistory([], True)
        cache = MagicMock()
        cache.find_one.return_value = None
        grant_collection = MagicMock()
        grant = {"_id": "user", "link_id": "prior", "auth_key": "private"}
        grant_collection.find_one.side_effect = [grant, None, grant, {"_id": "user"}]
        with (
            patch.object(playback_history.db, "get_collection", return_value=cache),
            patch.object(playback_history, "grants", return_value=grant_collection),
            patch.object(playback_history, "account_lock", side_effect=lambda _uid: nullcontext()),
            patch.object(playback_history, "_fetch_stremio", AsyncMock(return_value=snapshot)),
        ):
            self.assertFalse((await playback_history.fetch("stremio", "user")).complete)
            cache.update_one.assert_not_called()
            self.assertTrue((await playback_history.fetch("stremio", "user")).complete)
        where, update = cache.update_one.call_args.args
        self.assertEqual(where["_id"], "stremio:user:prior")
        self.assertGreater(update["$set"]["expires_at"], datetime.now(UTC) + timedelta(hours=5))
        self.assertEqual(update["$set"]["version"], playback_history.PLAYBACK_HISTORY_VERSION)
        self.assertNotIn("private", str(update))

    def test_disconnect_removes_derived_recommendations_and_history(self):
        database = MagicMock()
        with patch.object(state, "db", database):
            state._invalidate_history("abc", "stremio", {"link_id": "old"}, discard=True)
        collection = database.get_collection.return_value
        collection.delete_many.assert_any_call({"uid": "abc"})
        collection.delete_many.assert_any_call({"uid": "abc", "provider": "stremio", "link_id": "old"})


class TestPlaybackHistoryEdgeCases(unittest.TestCase):
    def test_malformed_nuvio_season_episode_not_treated_as_whole_show(self):
        watched = [
            {"content_id": "tt0877057", "content_type": "series", "season": "1", "episode": "2", "title": "Death Note"},
            {"content_id": "tt0877057", "content_type": "series", "season": -1, "episode": -1, "title": "Death Note"},
            {"content_id": "tt0877057", "content_type": "series", "season": None, "episode": None, "title": "Death Note"},
        ]
        captured = []
        with patch.object(playback_history, "anime_rows", side_effect=lambda rows: (captured.extend(rows), {})[1]):
            playback_history.nuvio_rows(watched, [])
        self.assertEqual([r["whole_show"] for r in captured], [False, False, True])


class TestWatchedTitlesLeftOut(unittest.IsolatedAsyncioTestCase):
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

    def test_title_normalization_nfkc_and_spaces(self):
        """Verify NFKC Unicode normalization handles full-width characters and whitespace cleanly."""
        # Full-width characters (e.g. Japanese IME typed Roman letters)
        full_width = "Ｓｔｅｉｎｓ；Ｇａｔｅ"
        normalized = normalize_title(full_width)
        self.assertEqual(normalized, "steins;gate")

        with_spaces = "  K-On!   "
        self.assertEqual(normalize_title(with_spaces), "k-on!")
