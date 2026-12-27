import tests  # noqa: F401  isort: skip

import asyncio
import unittest
from unittest.mock import AsyncMock, Mock, patch

from app.services import progress_sync, simkl_service
from app.services.mal_service import _resolve_new_status
from app.services.kitsu_service import _progress_changes
from app.services.simkl_membership import _compact
from app.services.sync_result import TrackerResult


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


if __name__ == "__main__":
    unittest.main()
