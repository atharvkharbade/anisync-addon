import tests  # noqa: F401  isort: skip

import unittest
from contextlib import nullcontext
from unittest.mock import AsyncMock, Mock, patch

from app.services.db import watched_push_state
from app.services.recommendations import history
from app.services.watched_titles import WatchedTitle, pending_titles, project_watched_titles


class TestTrackerInput(unittest.IsolatedAsyncioTestCase):
    async def test_tracker_loader_uses_raw_totals_and_never_fetches_playback(self):
        ids = {"mal_id": "1", "kitsu_id": "7"}
        rows = [
            history._show("Anime", [], ids, "completed", 0, episodes=13, progress=13, _tracker="mal"),
            history._show("Anime", [], ids, "watching", 0, episodes=12, progress=9, _tracker="anilist"),
            history._show(
                "Anime", [], ids, "watching", 0, episodes=12, progress=9, _tracker="kitsu",
                kitsu_attributes={"subtype": "tv", "episodeCount": 14},
            ),
        ]
        with (
            patch.object(history, "_fetch_tracker_rows", AsyncMock(return_value=(rows, history.HistoryShows()))),
            patch.object(history, "_mapping_index", return_value={}),
            patch.object(history.playback_history, "fetch", AsyncMock()) as playback,
            patch("app.services.watched_titles.db") as database,
        ):
            result = await history.fetch_tracker_shows({}, "uid")
            database.kitsu_meta_cache.find.return_value = []
            titles, deferred = project_watched_titles({}, result.values())
        playback.assert_not_awaited()
        self.assertEqual((titles[0].total, titles[0].progress, deferred), (12, 12, 0))

    async def test_projection_skips_playback_unknown_and_hidden_metadata(self):
        rows = [
            {"kitsu_id": "1", "progress": 1, "playback_only": True},
            {"kitsu_id": "2", "progress": 1},
            {"kitsu_id": "3", "progress": 1, "is_adult": True},
            {"kitsu_id": "4", "tracker_completed": True},
        ]
        with patch("app.services.watched_titles.db") as database:
            database.kitsu_meta_cache.find.return_value = [
                {"kitsu_id": "4", "data": {"data": {"attributes": {"subtype": "movie"}}}},
            ]
            titles, deferred = project_watched_titles({}, rows)
        self.assertEqual([(title.kitsu_id, title.kind) for title in titles], [("4", "movie")])
        self.assertEqual(deferred, 1)


class TestPushedState(unittest.TestCase):
    def test_automatic_range_omits_previously_confirmed_episodes(self):
        title = WatchedTitle("8", "series", 6, 12, "Anime")
        self.assertEqual(pending_titles([title], {"8": 4}), [(title, 4)])
        self.assertEqual(pending_titles([title], {"8": 6}), [])

    def test_checkpoint_keeps_previous_high_water_and_fences_consent(self):
        grant = {"_id": "uid", "link_id": "link", "watched_consent": "consent"}
        collection = Mock()
        collection.find_one.return_value = {"titles": {"8": 5}}
        with (
            patch.object(watched_push_state, "account_lock", return_value=nullcontext()),
            patch.object(watched_push_state, "grants") as grants,
            patch.object(watched_push_state, "db", {watched_push_state.COLLECTION: collection}),
        ):
            watched_push_state.checkpoint("stremio", grant, "import", {"8": 2})
        self.assertEqual(grants.return_value.find_one.call_args.args[0]["watched_consent"], "consent")
        self.assertEqual(grants.return_value.find_one.call_args.args[0]["watched_full"], "import")
        fields = collection.update_one.call_args.args[1]["$set"]
        self.assertEqual(fields["titles.8"], 5)
        self.assertEqual(fields["imported"], {"8": 2})
