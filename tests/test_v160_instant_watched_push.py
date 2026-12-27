import tests  # noqa: F401  isort: skip

import unittest
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock, patch

from app.services import watched_push
from app.services.watched_titles import PushResult

GRANT = {
    "_id": "viewer", "link_id": "link", "watched_consent": "consent",
    "watched_sync_enabled": True, "watched_request": "request", "watched_started": True,
}


def _finish(grant, mode, result, status="partial"):
    engine = Mock()
    engine.find_one.return_value = grant
    with (
        patch.object(watched_push, "grants", return_value=engine),
        patch.object(watched_push, "account_lock", return_value=nullcontext()),
    ):
        watched_push._finish("nuvio", grant, mode, result, status)
    return engine.update_one.call_args.args[1]


class TestUnfinishedRunsContinue(unittest.TestCase):
    def test_run_left_with_shows_to_fetch_continues_without_backoff(self):
        grant = {**GRANT, "watched_full": "import", "watched_failures": 3}
        result = PushResult(retry=True, partial=True, reasons={"metadata_pending", "titles_deferred:2"})
        before = datetime.now(UTC)
        update = _finish(grant, "full", result)
        self.assertIn("watched_failures", update["$unset"])
        self.assertTrue(update["$set"]["watched_bypass"])
        due = update["$set"]["watched_due_at"]
        self.assertLessEqual(due, before + watched_push.CONTINUE_AFTER + timedelta(seconds=5))
        self.assertNotIn("watched_full", update["$unset"])

    def test_real_problem_still_backs_off(self):
        grant = {**GRANT, "watched_failures": 1}
        result = PushResult(retry=True, partial=True, reasons={"metadata_pending", "nuvio_history_changed"})
        update = _finish(grant, "events", result)
        self.assertEqual(update["$set"]["watched_failures"], 2)
        self.assertNotIn("watched_bypass", update["$set"])

    def test_timeout_without_reason_label_backs_off(self):
        update = _finish(GRANT, "events", PushResult(retry=True))
        self.assertEqual(update["$set"]["watched_failures"], 1)


class TestSingleShowGoesOutNow(unittest.IsolatedAsyncioTestCase):
    def _queue(self, grant):
        collection = Mock()
        collection.find_one.return_value = grant
        collection.update_one.return_value.matched_count = 1
        row = {"kitsu_id": "50823", "progress": 11, "contiguous": True}
        with (
            patch.object(watched_push, "grants", return_value=collection),
            patch.object(watched_push, "account_lock", return_value=nullcontext()),
            patch.object(watched_push, "available", return_value=True),
        ):
            watched_push._queue_episode("viewer", row)
        return collection.update_one.call_args.args[1]["$set"]

    def test_episode_overrides_a_later_scheduled_run(self):
        later = datetime.now(UTC) + timedelta(hours=11)
        update = self._queue({**GRANT, "watched_due_at": later})
        self.assertLess(update["watched_due_at"], later)

    def test_episode_waits_during_failure_backoff(self):
        later = datetime.now(UTC) + timedelta(hours=2)
        update = self._queue({**GRANT, "watched_due_at": later, "watched_failures": 2})
        self.assertNotIn("watched_due_at", update)

    async def _claimed(self, grant):
        with patch.object(watched_push, "grants") as grants, patch.object(watched_push, "_sync", AsyncMock()) as sync:
            grants.return_value.find_one.return_value = grant
            grants.return_value.update_one.return_value.matched_count = 0
            await watched_push._run_claimed("viewer", "nuvio", "lease", "owner")
        return grants.return_value.update_one.call_args.args[1], sync

    async def test_events_run_only_needs_a_short_gap(self):
        recent = datetime.now(UTC) - timedelta(seconds=watched_push.EVENT_GAP.total_seconds() + 5)
        update, _ = await self._claimed({**GRANT, "watched_attempted_at": recent})
        self.assertIn("watched_attempted_at", update["$set"])

        just_now = datetime.now(UTC) - timedelta(seconds=2)
        update, _ = await self._claimed({**GRANT, "watched_attempted_at": just_now})
        self.assertLessEqual(update["$set"]["watched_due_at"], just_now + watched_push.EVENT_GAP)

    async def test_full_import_keeps_the_long_gap(self):
        recent = datetime.now(UTC) - timedelta(minutes=5)
        update, _ = await self._claimed({**GRANT, "watched_full": "import", "watched_attempted_at": recent})
        self.assertEqual(update["$set"]["watched_due_at"], recent + watched_push.MIN_INTERVAL)


class TestStaleStremioWatchedField(unittest.TestCase):
    def test_field_marking_only_videos_outside_the_show_is_rebuilt(self):
        from app.services.stremio_watched_push import _change
        from app.services.watched_titles import WatchedTitle

        # Re:ZERO S4 as Stremio stored it in June: anchored on ep 16 at position 1, every bit past ep 19.
        stale = "kitsu:49746:16:1:eJx74MMAAAM7AS0="
        title = WatchedTitle("49746", "series", 19, 19, "Re:ZERO S4")
        state = _change({"type": "series", "state": {"watched": stale, "video_id": "kitsu:49746:12", "timesWatched": 6}}, title, 0)
        self.assertTrue(state["watched"].startswith("kitsu:49746:19:19:"))

    def test_field_partly_outside_the_show_is_still_refused(self):
        import zlib
        from base64 import b64encode

        from app.lib.watched_bitfield import InvalidWatchedField
        from app.services.stremio_watched_push import _change
        from app.services.watched_titles import WatchedTitle

        # Anchored on ep 5 in place: ep 5 is a real episode, the second bit (ep 12) is past a 10-episode show.
        bits = bytearray(2)
        bits[0] |= 1 << 4
        bits[1] |= 1 << 3
        field = f"kitsu:1:5:5:{b64encode(zlib.compress(bytes(bits))).decode()}"
        title = WatchedTitle("1", "series", 6, 10, "Shorter list")
        with self.assertRaises(InvalidWatchedField):
            _change({"type": "series", "state": {"watched": field}}, title, 0)


if __name__ == "__main__":
    unittest.main()
