import tests  # noqa: F401  isort: skip

import unittest
from unittest.mock import AsyncMock, patch

from app.services import watched_push
from app.services.db.playback_grants import LinkConflict


class TestWatchedLockClash(unittest.IsolatedAsyncioTestCase):
    async def test_account_lock_clash_is_info_not_warning(self):
        with patch.object(watched_push, "available", return_value=True), \
                patch.object(watched_push, "claim_write_lease", return_value="owner"), \
                patch.object(watched_push, "release_write_lease"), \
                patch.object(watched_push, "_run_claimed", AsyncMock(side_effect=LinkConflict())):
            with self.assertLogs("anisync.sync", level="INFO") as logs:
                await watched_push.run("2000002", "nuvio")
        self.assertTrue(any("busy with another update" in line for line in logs.output))
        self.assertFalse(any("WARNING" in line for line in logs.output))

    async def test_other_errors_still_warn(self):
        with patch.object(watched_push, "available", return_value=True), \
                patch.object(watched_push, "claim_write_lease", return_value="owner"), \
                patch.object(watched_push, "release_write_lease"), \
                patch.object(watched_push, "_run_claimed", AsyncMock(side_effect=RuntimeError())):
            with self.assertLogs("anisync.sync", level="WARNING") as logs:
                await watched_push.run("2000002", "nuvio")
        self.assertTrue(any("Watched sync worker failed: RuntimeError" in line for line in logs.output))


if __name__ == "__main__":
    unittest.main()
