import tests  # noqa: F401  isort: skip

import asyncio
import operator
import unittest
from copy import deepcopy
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from app.services import playback_events as service
from app.services.db import events as store
from app.services.progress_sync import ParsedId, ResolvedIds
from app.services.sync_result import TrackerResult

_NOW = datetime(2026, 11, 21)
_UID = "uid"
_VIDEO = "kitsu:42:7"
_USER = {"uid": _UID, "tracking_events_enabled": True, "tracking_events_revision": "opt", "mal_access_token": "mal"}
_PARSED = {"source": "kitsu", "id": "42", "episode": 7, "season": None}
_IDS = ResolvedIds("42", "111", "222", "333")


def _match(doc, query):
    for key, condition in query.items():
        actual = doc.get(key)
        if key == "$or":
            if not any(_match(doc, part) for part in condition):
                return False
        elif isinstance(condition, dict):
            for op, expected in condition.items():
                if op == "$in":
                    matches = actual in expected
                elif op == "$ne":
                    matches = actual != expected
                else:
                    compare = {"$lte": operator.le, "$gte": operator.ge, "$gt": operator.gt}[op]
                    matches = actual is not None and compare(actual, expected)
                if not matches:
                    return False
        elif actual != condition:
            return False
    return True


class Cursor(list):
    def sort(self, key, direction):
        super().sort(key=lambda row: row[key], reverse=direction < 0)
        return self

    def limit(self, count):
        return self[:count]


class MemoryCollection:
    def __init__(self):
        self.records = {}

    def find_one(self, query, projection=None):
        return next(iter(self.find(query)), None)

    def find(self, query):
        return Cursor(deepcopy(row) for row in self.records.values() if _match(row, query))

    def insert_one(self, doc):
        if doc["_id"] in self.records:
            raise DuplicateKeyError("duplicate")
        self.records[doc["_id"]] = deepcopy(doc)

    def replace_one(self, query, doc):
        matched = self.find_one(query)
        if matched:
            self.records[matched["_id"]] = {"_id": matched["_id"], **deepcopy(doc)}
        return SimpleNamespace(matched_count=int(bool(matched)))

    def update_one(self, query, update, upsert=False):
        doc = self.find_one(query)
        if not doc:
            if not upsert:
                return SimpleNamespace(matched_count=0)
            doc = {**query, **deepcopy(update.get("$setOnInsert", {}))}
            self.insert_one(doc)
        for field, value in update.get("$set", {}).items():
            keys = field.split(".")
            target = doc
            for key in keys[:-1]:
                target = target.setdefault(key, {})
            target[keys[-1]] = value
        for field, value in update.get("$max", {}).items():
            doc[field] = max(doc.get(field, value), value)
        for field in update.get("$unset", {}):
            doc.pop(field, None)
        self.records[doc["_id"]] = doc
        return SimpleNamespace(matched_count=1)

    def delete_one(self, query):
        doc = self.find_one(query)
        if doc:
            del self.records[doc["_id"]]

    def find_one_and_update(self, query, update, *, sort, return_document):
        assert return_document == ReturnDocument.AFTER
        matches = self.find(query).sort(*sort[0])
        if matches:
            root = {"_id": matches[0]["_id"]}
            self.update_one(root, update)
            return self.find_one(root)
        return None


class JobTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = _NOW
        self.jobs = MemoryCollection()
        self.players = MemoryCollection()
        self.episodes = MemoryCollection()
        for name, value in (("jobs", self.jobs), ("sessions", self.players), ("episode_syncs", self.episodes)):
            mock = patch.object(store, name, value)
            mock.start()
            self.addCleanup(mock.stop)

        clock = patch.object(store, "utc_now", side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        active = patch.object(store, "active_user", return_value=_USER)
        active.start()
        self.addCleanup(active.stop)

    def player(self, action, position, duration):
        return service.accept_player(_USER, "series", ParsedId(**_PARSED), action, position, duration)

    def fallback(self, when=None):
        store.enqueue_fallback(_UID, _VIDEO, "opt", _PARSED, "series", when or self.now)

    def test_claims_expire_and_old_owner_cannot_settle(self):
        self.fallback()
        self.now += timedelta(seconds=120)
        first = store.claim_job()
        self.assertIsNotNone(first)
        self.assertIsNone(store.claim_job())
        self.now += timedelta(seconds=91)
        next_owner = store.claim_job()
        self.assertNotEqual(first["owner"], next_owner["owner"])
        store.finish_job(first, {"mal": "ok"}, retry=False)
        self.assertEqual(self.jobs.records[first["_id"]]["owner"], next_owner["owner"])
        store.finish_job(next_owner, {"mal": "ok"}, retry=False)
        self.assertEqual(self.jobs.records[first["_id"]]["state"], "settled")

    def test_three_retry_delays_then_settlement(self):
        self.fallback()
        self.now += timedelta(minutes=2)
        for delay in (2, 5, 15):
            job = store.claim_job()
            store.finish_job(job, {"mal": "retry"}, retry=True)
            self.assertEqual(self.jobs.records[job["_id"]]["due_at"], self.now + timedelta(minutes=delay))
            self.now += timedelta(minutes=delay)
        job = store.claim_job()
        store.finish_job(job, {"mal": "retry"}, retry=True)
        self.assertEqual(self.jobs.records[job["_id"]]["state"], "settled")
        self.assertIsNone(store.claim_job())

    def test_fallback_due_is_fixed_and_event_takes_over_existing_or_racing_enqueue(self):
        self.fallback()
        self.fallback(_NOW + timedelta(seconds=30))
        fallback = next(iter(self.jobs.records.values()))
        self.assertEqual(fallback["due_at"], _NOW + timedelta(seconds=120))
        self.now += timedelta(seconds=60)
        self.player("start", 0, 0)
        self.assertFalse(self.jobs.records)
        self.fallback()
        self.assertFalse(self.jobs.records)

        # Simulate enqueue observing an older snapshot while a player event commits.
        with patch.object(store, "player_updated", return_value=False):
            self.fallback()
        self.now += timedelta(seconds=120)
        claimed = store.claim_job()
        self.assertFalse(service._job_is_current(claimed))

    def test_settled_fallback_keeps_retention_and_does_not_block_a_new_request(self):
        self.fallback()
        self.now += timedelta(seconds=120)
        first = store.claim_job()
        store.finish_job(first, {"mal": "final"}, retry=False)
        self.fallback()
        self.assertEqual(len(self.jobs.records), 2)
        self.assertEqual(self.jobs.records[first["_id"]]["state"], "settled")
        self.assertEqual(self.jobs.records[first["_id"]]["purge_at"], self.now + timedelta(days=1))

    def test_below_threshold_stop_preserves_duration_and_is_not_recovered(self):
        self.player("start", 95, 100)
        self.now += timedelta(seconds=30)
        jobs, _ = self.player("stop", 20, 0)
        self.assertEqual(len(jobs), 1)
        self.assertTrue(jobs[0].endswith(":simkl_stop"))
        self.assertEqual(self.jobs.records[jobs[0]]["duration"], 100)
        self.now += timedelta(minutes=31)
        service._enqueue_recoveries()
        self.assertEqual(len(self.jobs.records), 1)

    def test_duplicate_stop_and_next_generation_preserve_prior_jobs(self):
        self.player("start", 0, 100)
        first_jobs, _ = self.player("stop", 84, 0)
        self.assertEqual(first_jobs, self.player("stop", 84, 0)[0])
        self.now += timedelta(seconds=1)
        self.player("start", 0, 0)
        played = next(iter(self.players.records.values()))
        self.assertEqual(played["duration"], 0)
        self.assertNotEqual(played["generation"], self.jobs.records[first_jobs[0]]["generation"])
        self.assertSetEqual(set(first_jobs), set(self.jobs.records))

    def test_latest_recovery_sample_and_current_configured_threshold(self):
        self.player("start", 97, 100)
        self.now += timedelta(minutes=1)
        self.player("start", 60, 100)
        self.now += timedelta(minutes=31)
        service._enqueue_recoveries()
        self.assertFalse(self.jobs.records)
        self.player("pause", 91, 100)
        self.now += timedelta(minutes=31)
        with patch.object(store, "active_user", return_value={**_USER, "tracking_events_threshold": 95}):
            service._enqueue_recoveries()
        self.assertFalse(self.jobs.records)
        self.player("pause", 96, 100)
        self.now += timedelta(minutes=31)
        service._enqueue_recoveries()
        self.assertEqual(next(iter(self.jobs.records.values()))["kind"], "recovery")

    def test_real_stop_invalidates_a_queued_recovery(self):
        self.player("start", 99, 100)
        self.now += timedelta(minutes=31)
        service._enqueue_recoveries()
        recovery = store.claim_job()
        self.assertEqual(recovery["kind"], "recovery")
        self.player("stop", 60, 100)
        self.assertFalse(service._job_is_current(recovery))

    async def test_movie_stop_uses_history_path_without_scrobble(self):
        job_ids, mirror = service.accept_player(_USER, "movie", ParsedId("kitsu", "42", 1), "stop", 80, 100)
        self.assertIsNone(mirror)
        self.assertEqual(len(job_ids), 1)
        with (
            patch.object(service, "claim_write_lease", return_value="lease"),
            patch.object(service, "release_write_lease"),
            patch.object(service, "resolve_ids", AsyncMock(return_value=_IDS)),
            patch.object(service, "sync_episode", new_callable=AsyncMock) as sync,
            patch.object(service, "sync_scrobble", new_callable=AsyncMock) as scrobble,
        ):
            await service.process_job(store.claim_job(job_ids[0]))
        self.assertIn("simkl", sync.call_args.kwargs["trackers"])
        self.assertEqual(sync.call_args.kwargs["content_type"], "movie")
        self.assertNotIn("simkl_result", sync.call_args.kwargs)
        scrobble.assert_not_awaited()

    async def test_retry_only_unresolved_trackers_and_preserves_watch_ledger(self):
        self.player("start", 0, 100)
        ids, _ = self.player("stop", 90, 100)
        stop = next(job for job in ids if job.endswith(":stop"))
        calls = []

        async def tracker_sync(user, ids, episode, *, trackers, on_result, allow_rewatch, **kwargs):
            calls.append((trackers, allow_rewatch))
            for tracker in trackers:
                result = TrackerResult("ok")
                if len(calls) == 1 and tracker == "kitsu":
                    result = TrackerResult("skipped", "busy")
                on_result(tracker, result)

        with (
            patch.object(service, "claim_write_lease", return_value="lease"),
            patch.object(service, "release_write_lease"),
            patch.object(service, "resolve_ids", AsyncMock(return_value=_IDS)),
            patch.object(service, "sync_episode", side_effect=tracker_sync),
            patch.object(service, "record_sync_results") as records,
        ):
            first = store.claim_job(stop)
            await service.process_job(first)
            self.assertEqual(self.jobs.records[stop]["outcomes"]["kitsu"], "retry")
            self.assertEqual(self.jobs.records[stop]["outcomes"]["mal"], "ok")
            self.assertEqual(self.jobs.records[stop]["due_at"], self.now + timedelta(minutes=2))
            self.assertEqual(records.call_args.kwargs["source"], "events")
            self.now += timedelta(minutes=2)
            await service.process_job(store.claim_job(stop))
        self.assertEqual(calls, [({"mal", "anilist", "kitsu"}, True), ({"kitsu"}, False)])
        self.assertEqual(self.jobs.records[stop]["state"], "settled")
        self.assertEqual(store.completed_trackers("uid:42:7", self.now), {"mal", "anilist", "kitsu"})

    async def test_simkl_resume_is_separate_from_existing_watched_claim(self):
        store.mark_tracker_done("uid:42:7", _UID, "simkl")
        self.player("start", 0, 100)
        first, _ = self.player("stop", 20, 100)
        self.player("start", 0, 100)
        following, _ = self.player("stop", 90, 100)
        with (
            patch.object(service, "claim_write_lease", return_value="lease"),
            patch.object(service, "release_write_lease"),
            patch.object(service, "resolve_ids", AsyncMock(return_value=_IDS)),
            patch.object(service, "sync_scrobble", AsyncMock(return_value=TrackerResult("skipped", "playback saved"))) as scrobble,
            patch.object(service, "record_sync_results"),
        ):
            for job_id in (first[0], following[0]):
                await service.process_job(store.claim_job(job_id))
        scrobble.assert_awaited_once()
        self.assertEqual(self.jobs.records[first[0]]["outcomes"], {"simkl": "ok"})
        self.assertEqual(self.jobs.records[following[0]]["outcomes"], {"simkl": "final"})

    async def test_title_lease_released_if_worker_is_cancelled(self):
        self.fallback()
        self.now += timedelta(minutes=2)
        job = store.claim_job()
        entered = asyncio.Event()

        async def wait_in_sync(*args, **kwargs):
            entered.set()
            await asyncio.Future()

        with (
            patch.object(service, "claim_write_lease", return_value="lease"),
            patch.object(service, "release_write_lease") as release,
            patch.object(service, "resolve_ids", AsyncMock(return_value=_IDS)),
            patch.object(service, "sync_episode", side_effect=wait_in_sync),
        ):
            task = asyncio.create_task(service.process_job(job))
            await asyncio.wait_for(entered.wait(), timeout=1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        release.assert_called_once_with("title_sync:uid:42", "lease")
        self.assertEqual(self.jobs.records[job["_id"]]["state"], "claimed")

    async def test_library_batches_simkl_exact_episodes_and_count_tracker_highest(self):
        job_id = service.accept_library(
            _USER, "series", ParsedId("kitsu", "42", 1),
            [ParsedId("kitsu", "42", 3, 2), ParsedId("kitsu", "42", 5, 2)],
        )
        calls = []

        async def tracker_sync(user, ids, episode, *, trackers, on_result, allow_rewatch, simkl_episodes=None, **kwargs):
            calls.append((episode, trackers, allow_rewatch, simkl_episodes))
            for tracker in trackers:
                on_result(tracker, TrackerResult("ok"))

        with (
            patch.object(service, "claim_write_lease", return_value="lease"),
            patch.object(service, "release_write_lease"),
            patch.object(service, "resolve_ids", AsyncMock(return_value=_IDS)),
            patch.object(service, "sync_episode", side_effect=tracker_sync),
            patch.object(service, "record_sync_results"),
        ):
            await service.process_job(store.claim_job(job_id))
        self.assertEqual(calls, [
            (5, {"mal", "anilist", "kitsu"}, False, None),
            (5, {"simkl"}, False, [(2, 3), (2, 5)]),
        ])
        # Season 2 marks carry the season in their key, so they never collide with S1 marks.
        self.assertEqual(store.completed_trackers("uid:42:s2:3", self.now), {"simkl"})
