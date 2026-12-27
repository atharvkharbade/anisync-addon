import tests  # noqa: F401  isort: skip

import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

from app.services import watched_titles


class WarmMetadataTests(unittest.IsolatedAsyncioTestCase):
    async def test_fetches_missing_and_purged_only_up_to_limit(self):
        now = datetime.now(UTC)
        rows = [
            {"kitsu_id": "1", "progress": 3}, {"kitsu_id": "2", "progress": 1},
            {"kitsu_id": "3", "tracker_completed": True}, {"kitsu_id": "4", "progress": 2},
            {"kitsu_id": "5", "progress": 0}, {"kitsu_id": "6", "progress": 4, "playback_only": True},
        ]
        cache = MagicMock()
        cache.find.return_value = [
            {"kitsu_id": "1", "expires_at": now + timedelta(days=1)},
            {"kitsu_id": "2", "expires_at": now - timedelta(days=40)},
        ]
        fetch = AsyncMock(return_value={})
        with (
            patch.object(watched_titles.db, "kitsu_meta_cache", cache),
            patch("app.routes.meta.fetchers.fetch_kitsu_meta", fetch),
        ):
            remaining = await watched_titles.warm_metadata({"hide_nsfw": True}, rows, limit=2)
        self.assertEqual(remaining, 1)
        self.assertEqual(sorted(call.args[0] for call in fetch.await_args_list), ["2", "3"])
        self.assertTrue(all(call.kwargs == {"allow_nsfw": False} for call in fetch.await_args_list))

    async def test_fetch_errors_do_not_raise(self):
        cache = MagicMock()
        cache.find.return_value = []
        with (
            patch.object(watched_titles.db, "kitsu_meta_cache", cache),
            patch("app.routes.meta.fetchers.fetch_kitsu_meta", AsyncMock(side_effect=RuntimeError)),
        ):
            self.assertEqual(await watched_titles.warm_metadata({}, [{"kitsu_id": "9", "progress": 1}]), 0)


if __name__ == "__main__":
    unittest.main()
