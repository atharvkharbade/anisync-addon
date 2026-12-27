import tests  # noqa: F401  isort: skip

import asyncio
import datetime
import unittest
from unittest.mock import AsyncMock, Mock, patch

from app.api import anilist as anilist_api
from app.api.simkl import SimklTokenInvalidError
from app.routes.meta.stremio import map_kitsu_to_stremio
from app.services import anilist_service, mal_service, progress_sync, simkl_service
from app.services.db.watchlist import _resolve_canonical_tracker_data
from app.services.kitsu_service import _progress_changes
from app.services.mal_service import _resolve_new_status
from app.services.simkl_membership import _compact
from app.services.simkl_service import UpdateStatus, sync_simkl
from app.services.sync_result import TrackerResult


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


class RewatchCompletedSettingTest(unittest.TestCase):
    def test_mal_completed_left_alone_only_when_off(self):
        self.assertEqual(_resolve_new_status("completed", 1, 12, 12), "watching")
        self.assertIsNone(_resolve_new_status("completed", 1, 12, 12, allow_rewatch=False))
        # odd data: completed with fewer watched than played still stays completed
        self.assertIsNone(_resolve_new_status("completed", 5, 0, 12, allow_rewatch=False))
        # an existing rewatch keeps counting
        self.assertEqual(_resolve_new_status("completed", 5, 4, 12, is_rewatching=True, allow_rewatch=False), "watching")

    def test_kitsu_completed_left_alone_when_off(self):
        entry = {"status": "completed", "progress": 12}
        self.assertTrue(_progress_changes(entry, 1, 12))
        self.assertEqual(_progress_changes(entry, 1, 12, allow_rewatch=False), {})

    def test_setting_reaches_every_tracker(self):
        user = {
            "uid": "u", "rewatch_completed": False, "sync_unlisted": True,
            "mal_access_token": "m", "anilist_token": "a", "simkl_access_token": "s",
        }
        ids = progress_sync.ResolvedIds(kitsu_id=None, mal_id="1", anilist_id="2", simkl_id="3")
        mal, anilist, simkl = (AsyncMock(return_value=TrackerResult("ok")) for _ in range(3))
        with patch.object(progress_sync, "sync_mal", mal), patch.object(progress_sync, "sync_anilist", anilist), \
             patch.object(progress_sync, "sync_simkl", simkl), \
             patch.object(progress_sync, "record_sync_results", Mock()), \
             patch("app.routes.meta.fetch_anizp_metadata", AsyncMock(return_value=None)):
            asyncio.run(progress_sync.sync_episode(user, ids, 1, content_type="series"))
        self.assertIs(mal.await_args.kwargs["allow_rewatch"], False)
        self.assertIs(anilist.await_args.kwargs["allow_rewatch"], False)
        self.assertIs(simkl.await_args.kwargs["allow_rewatch"], False)

    def test_default_keeps_rewatch_and_simkl_untouched(self):
        user = {"uid": "u", "mal_access_token": "m", "simkl_access_token": "s"}
        ids = progress_sync.ResolvedIds(kitsu_id=None, mal_id="1", anilist_id=None, simkl_id="3")
        mal, simkl = AsyncMock(return_value=TrackerResult("ok")), AsyncMock(return_value=TrackerResult("ok"))
        with patch.object(progress_sync, "sync_mal", mal), patch.object(progress_sync, "sync_simkl", simkl), \
             patch.object(progress_sync, "record_sync_results", Mock()), \
             patch("app.routes.meta.fetch_anizp_metadata", AsyncMock(return_value=None)):
            asyncio.run(progress_sync.sync_episode(user, ids, 1, content_type="series"))
            asyncio.run(progress_sync.sync_episode(user, ids, 1, content_type="series", allow_rewatch=False))
        self.assertNotIn("allow_rewatch", mal.await_args_list[0].kwargs)
        self.assertIs(mal.await_args_list[1].kwargs["allow_rewatch"], False)
        # the internal event-retry guard does not reach Simkl
        self.assertTrue(all("allow_rewatch" not in call.kwargs for call in simkl.await_args_list))

    def test_simkl_membership_keeps_status_and_completed_check(self):
        items = _compact([
            {"status": "completed", "show": {"ids": {"simkl": 3, "mal": 1}}},
            {"status": "watching", "show": {"ids": {"simkl": 4}}},
        ])
        self.assertEqual(items[0]["status"], "completed")
        self.assertTrue(simkl_service.is_completed_on_list(items, {"mal": "1"}))
        self.assertFalse(simkl_service.is_completed_on_list(items, {"simkl": "4"}))
        self.assertFalse(simkl_service.is_completed_on_list(items, {"simkl": "9"}))

    def test_simkl_history_skips_completed_show_when_off(self):
        user = {"uid": "u", "simkl_access_token": "s"}
        membership = [{"ids": {"simkl": 3}, "status": "completed"}]
        history = AsyncMock()
        with patch.object(simkl_service, "get_simkl_membership", AsyncMock(return_value=membership)), \
             patch.object(simkl_service.simkl_api, "sync_history", history):
            result = asyncio.run(simkl_service.sync_simkl_result(
                user, None, None, None, 1, "series", True, simkl_id="3", allow_rewatch=False,
            ))
        self.assertEqual((result.status, result.reason), ("skipped", "completed, rewatch off"))
        history.assert_not_called()


class TestDirectCompletedStartDates(unittest.IsolatedAsyncioTestCase):
    async def test_anilist_direct_completed_sets_started_at_once(self):
        self.assertIn("startedAt", anilist_api.MEDIA_QUERY)
        self.assertIn("$startedAt: FuzzyDateInput", anilist_api.SAVE_MUTATION)

        today = datetime.datetime.now(datetime.UTC).date()
        expected_date = {"year": today.year, "month": today.month, "day": today.day}
        user = {"uid": "u1", "anilist_token": "tok", "anilist_consecutive_auth_errors": 0}

        # Unlisted / fresh show jumped to ep 13 (Completed) -> sends started_at = today
        media_unlisted = {
            "id": 999,
            "title": {"english": "Fragrant Flower"},
            "episodes": 13,
            "format": "TV",
            "mediaListEntry": None,
        }
        save_mock = AsyncMock(return_value={"status": "COMPLETED", "progress": 13})
        with (
            patch.object(anilist_service.al_api, "get_media_status", AsyncMock(return_value=media_unlisted)),
            patch.object(anilist_service.al_api, "save_entry", save_mock),
        ):
            await anilist_service.sync_anilist_result(user, "999", 13, True)
        self.assertEqual(save_mock.await_args.kwargs.get("started_at"), expected_date)

        # Unset startedAt dict with null year also counts as missing
        media_null_start = {
            "id": 999,
            "title": {"english": "Fragrant Flower"},
            "episodes": 13,
            "format": "TV",
            "mediaListEntry": {"progress": 0, "status": "PLANNING", "repeat": 0, "startedAt": {"year": None, "month": None, "day": None}},
        }
        save_null = AsyncMock(return_value={"status": "COMPLETED", "progress": 13})
        with (
            patch.object(anilist_service.al_api, "get_media_status", AsyncMock(return_value=media_null_start)),
            patch.object(anilist_service.al_api, "save_entry", save_null),
        ):
            await anilist_service.sync_anilist_result(user, "999", 13, True)
        self.assertEqual(save_null.await_args.kwargs.get("started_at"), expected_date)

        # Entry with progress > 0 -> no started_at sent
        media_in_progress = {
            "id": 999,
            "title": {"english": "Fragrant Flower"},
            "episodes": 13,
            "format": "TV",
            "mediaListEntry": {"progress": 5, "status": "CURRENT", "repeat": 0, "startedAt": {"year": None}},
        }
        save_prog = AsyncMock(return_value={"status": "COMPLETED", "progress": 13})
        with (
            patch.object(anilist_service.al_api, "get_media_status", AsyncMock(return_value=media_in_progress)),
            patch.object(anilist_service.al_api, "save_entry", save_prog),
        ):
            await anilist_service.sync_anilist_result(user, "999", 13, True)
        self.assertNotIn("started_at", save_prog.await_args.kwargs)

        # Entry with existing startedAt -> never overwritten
        media_has_start = {
            "id": 999,
            "title": {"english": "Fragrant Flower"},
            "episodes": 13,
            "format": "TV",
            "mediaListEntry": {"progress": 0, "status": "CURRENT", "repeat": 0, "startedAt": {"year": 2025, "month": 1, "day": 1}},
        }
        save_keep = AsyncMock(return_value={"status": "COMPLETED", "progress": 13})
        with (
            patch.object(anilist_service.al_api, "get_media_status", AsyncMock(return_value=media_has_start)),
            patch.object(anilist_service.al_api, "save_entry", save_keep),
        ):
            await anilist_service.sync_anilist_result(user, "999", 13, True)
        self.assertNotIn("started_at", save_keep.await_args.kwargs)

        # Rewatch -> no started_at sent
        media_rewatch = {
            "id": 999,
            "title": {"english": "Fragrant Flower"},
            "episodes": 13,
            "format": "TV",
            "mediaListEntry": {"progress": 0, "status": "REPEATING", "repeat": 1, "startedAt": {"year": None}},
        }
        save_rw = AsyncMock(return_value={"status": "COMPLETED", "progress": 13})
        with (
            patch.object(anilist_service.al_api, "get_media_status", AsyncMock(return_value=media_rewatch)),
            patch.object(anilist_service.al_api, "save_entry", save_rw),
        ):
            await anilist_service.sync_anilist_result(user, "999", 13, True)
        self.assertNotIn("started_at", save_rw.await_args.kwargs)

    def test_mal_watch_dates_for_direct_completed_movie_and_rewatch(self):
        today_str = datetime.date.today().strftime("%Y-%m-%d")

        # Unlisted / fresh jump to episode 13 -> start == finish == today
        self.assertEqual(mal_service._watch_dates(None, 13, 13), (today_str, today_str))
        self.assertEqual(mal_service._watch_dates({"num_episodes_watched": 0}, 13, 13), (today_str, today_str))

        # Progress > 0 -> no start date added, finish date set
        self.assertEqual(mal_service._watch_dates({"num_episodes_watched": 5}, 13, 13), ("", today_str))

        # Existing start_date preserved
        self.assertEqual(
            mal_service._watch_dates({"num_episodes_watched": 0, "start_date": "2025-02-03"}, 13, 13),
            ("2025-02-03", today_str),
        )

        # Rewatch -> empty tuple
        self.assertEqual(
            mal_service._watch_dates({"num_episodes_watched": 0, "is_rewatching": True}, 13, 13),
            ("", ""),
        )

        # 1-episode movie -> start == finish == today
        self.assertEqual(mal_service._watch_dates(None, 1, 1), (today_str, today_str))
