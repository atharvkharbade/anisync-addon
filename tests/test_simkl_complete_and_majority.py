import tests  # noqa: F401  isort: skip

import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from app.services.simkl_service import UpdateStatus, sync_simkl
from app.services.db.watchlist import _resolve_canonical_tracker_data
from app.routes.meta.stremio import map_kitsu_to_stremio
from app.api.simkl import SimklTokenInvalidError


class TestSimklCompletion(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.user = {
            "uid": "test_user_123",
            "simkl_access_token": "valid_token",
            "simkl_token_expired": False,
        }

    @patch("app.api.simkl.add_to_list", new_callable=AsyncMock)
    @patch("app.api.simkl.sync_history", new_callable=AsyncMock)
    async def test_simkl_complete_on_final_episode(self, mock_sync_history, mock_add_to_list):
        mock_sync_history.return_value = True
        mock_add_to_list.return_value = True

        status = await sync_simkl(
            user=self.user,
            kitsu_id="123",
            mal_id="456",
            anilist_id="789",
            episode=12,
            content_type="show",
            sync_unlisted=True,
            simkl_id="999",
            total_episodes=12,
        )

        self.assertEqual(status, UpdateStatus.OK)
        mock_sync_history.assert_awaited_once()
        mock_add_to_list.assert_awaited_once_with(
            token="valid_token",
            ids={"kitsu": "123", "mal": 456, "anilist": 789, "simkl": 999},
            status="completed",
            content_type="show",
        )

    @patch("app.api.simkl.add_to_list", new_callable=AsyncMock)
    @patch("app.api.simkl.sync_history", new_callable=AsyncMock)
    async def test_simkl_not_completed_when_below_total(self, mock_sync_history, mock_add_to_list):
        mock_sync_history.return_value = True

        status = await sync_simkl(
            user=self.user,
            kitsu_id="123",
            mal_id="456",
            anilist_id="789",
            episode=10,
            content_type="show",
            sync_unlisted=True,
            total_episodes=12,
        )

        self.assertEqual(status, UpdateStatus.OK)
        mock_sync_history.assert_awaited_once()
        mock_add_to_list.assert_not_awaited()

    @patch("app.api.simkl.add_to_list", new_callable=AsyncMock)
    @patch("app.api.simkl.sync_history", new_callable=AsyncMock)
    async def test_simkl_complete_movie(self, mock_sync_history, mock_add_to_list):
        mock_sync_history.return_value = True
        mock_add_to_list.return_value = True

        status = await sync_simkl(
            user=self.user,
            kitsu_id="123",
            mal_id="456",
            anilist_id="789",
            episode=1,
            content_type="movie",
            sync_unlisted=True,
            total_episodes=None,
        )

        self.assertEqual(status, UpdateStatus.OK)
        mock_sync_history.assert_awaited_once()
        mock_add_to_list.assert_awaited_once_with(
            token="valid_token",
            ids={"kitsu": "123", "mal": 456, "anilist": 789},
            status="completed",
            content_type="movie",
        )

    @patch("app.api.simkl.add_to_list", new_callable=AsyncMock)
    @patch("app.api.simkl.sync_history", new_callable=AsyncMock)
    async def test_simkl_add_to_list_failure_does_not_fail_sync(self, mock_sync_history, mock_add_to_list):
        mock_sync_history.return_value = True
        mock_add_to_list.side_effect = RuntimeError("Simkl network timeout")

        status = await sync_simkl(
            user=self.user,
            kitsu_id="123",
            mal_id="456",
            anilist_id="789",
            episode=12,
            content_type="show",
            sync_unlisted=True,
            total_episodes=12,
        )

        # Still returns OK because history was recorded; list update failure is non-fatal
        self.assertEqual(status, UpdateStatus.OK)
        mock_sync_history.assert_awaited_once()
        mock_add_to_list.assert_awaited_once()

    @patch("app.services.db.handle_invalid_simkl_token")
    @patch("app.api.simkl.add_to_list", new_callable=AsyncMock)
    @patch("app.api.simkl.sync_history", new_callable=AsyncMock)
    async def test_simkl_add_to_list_token_invalid_fails(self, mock_sync_history, mock_add_to_list, mock_handle_invalid):
        mock_sync_history.return_value = True
        mock_add_to_list.side_effect = SimklTokenInvalidError("Token expired")

        status = await sync_simkl(
            user=self.user,
            kitsu_id="123",
            mal_id="456",
            anilist_id="789",
            episode=12,
            content_type="show",
            sync_unlisted=True,
            total_episodes=12,
        )

        self.assertEqual(status, UpdateStatus.FAIL)
        mock_handle_invalid.assert_called_once_with("test_user_123", expected_token="valid_token")


class TestConsensusResolution(unittest.TestCase):
    def test_majority_vote_three_trackers(self):
        entries = [
            {"tracker": "mal", "status": "watching", "progress": 10, "total_episodes": 12, "score": 8},
            {"tracker": "anilist", "status": "watching", "progress": 10, "total_episodes": 12, "score": 8},
            {"tracker": "simkl", "status": "watching", "progress": 10, "total_episodes": 13, "score": 0},
        ]
        res = _resolve_canonical_tracker_data(entries)
        self.assertEqual(res["total_episodes"], 12)
        self.assertEqual(res["progress"], 10)
        self.assertEqual(res["status"], "watching")

    def test_tie_break_status_priority(self):
        entries = [
            {"tracker": "anilist", "status": "completed", "progress": 12, "total_episodes": 12, "score": 9},
            {"tracker": "simkl", "status": "watching", "progress": 12, "total_episodes": 13, "score": 0},
        ]
        res = _resolve_canonical_tracker_data(entries)
        self.assertEqual(res["total_episodes"], 12)
        self.assertEqual(res["status"], "completed")
        self.assertEqual(res["progress"], 12)

    def test_tie_break_equal_status_priority(self):
        entries = [
            {"tracker": "mal", "status": "watching", "progress": 5, "total_episodes": 12, "score": 7},
            {"tracker": "simkl", "status": "watching", "progress": 5, "total_episodes": 13, "score": 0},
        ]
        res = _resolve_canonical_tracker_data(entries)
        self.assertEqual(res["total_episodes"], 12)
        self.assertEqual(res["status"], "watching")

    def test_three_way_disagreement(self):
        entries = [
            {"tracker": "mal", "status": "watching", "progress": 6, "total_episodes": 12, "score": 7},
            {"tracker": "anilist", "status": "watching", "progress": 6, "total_episodes": 13, "score": 8},
            {"tracker": "simkl", "status": "watching", "progress": 6, "total_episodes": 14, "score": 0},
        ]
        res = _resolve_canonical_tracker_data(entries)
        self.assertEqual(res["total_episodes"], 12)  # MAL priority fallback

    def test_single_tracker(self):
        entries = [
            {"tracker": "simkl", "status": "watching", "progress": 3, "total_episodes": 13, "score": 0},
        ]
        res = _resolve_canonical_tracker_data(entries)
        self.assertEqual(res["total_episodes"], 13)
        self.assertEqual(res["progress"], 3)

    def test_no_episode_data(self):
        entries = [
            {"tracker": "mal", "status": "watching", "progress": 5, "total_episodes": 0, "score": 0},
            {"tracker": "anilist", "status": "watching", "progress": 5, "total_episodes": None, "score": 0},
        ]
        res = _resolve_canonical_tracker_data(entries)
        self.assertIsNone(res["total_episodes"])
        self.assertEqual(res["progress"], 5)  # Not clamped to 0

    def test_watch_progress_clamping(self):
        entries = [
            {"tracker": "mal", "status": "completed", "progress": 12, "total_episodes": 12, "score": 8},
            {"tracker": "simkl", "status": "watching", "progress": 13, "total_episodes": 13, "score": 0},
        ]
        res = _resolve_canonical_tracker_data(entries)
        self.assertEqual(res["total_episodes"], 12)
        self.assertEqual(res["progress"], 12)  # Raw 13 clamped to 12
        self.assertEqual(res["status"], "completed")


class TestStremioEpisodeGuard(unittest.TestCase):
    def test_map_kitsu_to_stremio_phantom_guard(self):
        # Dummy Kitsu data reporting 13 episodes
        kitsu_data = {
            "data": {
                "id": "46522",
                "attributes": {
                    "canonicalTitle": "Trapped in a Dating Sim Season 2",
                    "episodeCount": 13,
                    "subtype": "tv",
                },
            }
        }
        # Run mapping with canonical_total_episodes=12 and watched_progress=12
        meta = map_kitsu_to_stremio(
            kitsu_data=kitsu_data,
            meta_id="kitsu:46522",
            show_watched_tags=True,
            watched_progress=12,
            canonical_total_episodes=12,
        )

        videos = meta.get("videos", [])
        self.assertEqual(len(videos), 12)
        ep_numbers = [v["episode"] for v in videos]
        self.assertNotIn(13, ep_numbers)

        # All 12 episodes should have [Watched] tag, and no 13th episode exists
        for v in videos:
            self.assertTrue(v["title"].startswith("[Watched]"))


if __name__ == "__main__":
    unittest.main()
