import tests  # noqa: F401  isort: skip

import unittest
from base64 import b64encode
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch
from zlib import compress

from app.services.db import playback_grants as state
from app.services.recommendations import history, playback_history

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
