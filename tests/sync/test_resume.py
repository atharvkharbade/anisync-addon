import tests  # noqa: F401  isort: skip

import copy
import datetime
import json
import unittest
from contextlib import ExitStack
from datetime import UTC, timedelta
from datetime import datetime as DateTime
from unittest.mock import AsyncMock, MagicMock, patch

import mongomock

from app.api import nuvio, stremio
from app.factory import create_app
from app.routes.auth import watched_sync as watched_sync_route
from app.services import nuvio_user_auth, playback_events, resume_sync
from app.services.db import account_cleanup
from app.services.db import events as store
from app.services.progress_sync import ParsedId, ResolvedIds


async def _fake_with_access(_grant, fn):
    return await fn("tok")


class _ResumeStoreHarness:
    def __init__(self):
        self.db = mongomock.MongoClient().test
        self.sessions = self.db.get_collection("player_sessions")
        self.jobs = self.db.get_collection("event_jobs")
        self.episode_syncs = self.db.get_collection("episode_syncs")
        self.resume_writes = self.db.get_collection("resume_writes")
        self.users = self.db.get_collection("users")
        self.stremio_grants = self.db.get_collection("stremio_user_grants")
        self.nuvio_grants = self.db.get_collection("nuvio_user_grants")
        self.kitsu_cache = self.db.get_collection("kitsu_meta_cache")
        self.leases = self.db.get_collection("tracker_write_leases")
        self.jobs.create_index("resume_key", unique=True, partialFilterExpression={"resume_key": {"$exists": True}})
        self.jobs.create_index("fallback_key", unique=True, partialFilterExpression={"fallback_key": {"$exists": True}})

    def grants_fn(self, provider: str):
        return self.stremio_grants if provider == "stremio" else self.nuvio_grants


class TestResumeSync(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.h = _ResumeStoreHarness()
        self.now = datetime.datetime(2026, 12, 16, 10, 0, 0)
        self.user = {
            "uid": "2000002",
            "is_guest": False,
            "tracking_events_enabled": True,
            "tracking_events_revision": "rev1",
            "tracking_events_threshold": 75,
            "hide_nsfw": True,
        }
        self.h.users.insert_one(dict(self.user))
        self.stack = ExitStack()
        self.stack.enter_context(patch.object(store, "db", self.h.db))
        self.stack.enter_context(patch.object(store, "users_collection", self.h.users))
        self.stack.enter_context(patch.object(store, "sessions", self.h.sessions))
        self.stack.enter_context(patch.object(store, "jobs", self.h.jobs))
        self.stack.enter_context(patch.object(store, "episode_syncs", self.h.episode_syncs))
        self.stack.enter_context(patch.object(store, "resume_writes", self.h.resume_writes))
        self.stack.enter_context(patch.object(store, "utc_now", side_effect=lambda: self.now))
        self.stack.enter_context(patch.object(resume_sync, "db", self.h.db))
        self.stack.enter_context(patch.object(resume_sync, "grants", side_effect=self.h.grants_fn))
        self.stack.enter_context(patch("app.services.db.playback_grants.db", self.h.db))
        self.stack.enter_context(patch("app.services.db.write_leases.db", self.h.db))
        self.stack.enter_context(
            patch.object(resume_sync, "account_lock", create=True, return_value=MagicMock(__enter__=MagicMock(), __exit__=MagicMock(return_value=False)))
        )

    def tearDown(self):
        self.stack.close()

    def _enable_apps(self, *, stremio_on=False, nuvio_on=False):
        if stremio_on:
            self.h.stremio_grants.replace_one(
                {"_id": "2000002"},
                {"_id": "2000002", "auth_key": "st-key", "account_id": "s-acc", "expired": False, "resume_sync_enabled": True},
                upsert=True,
            )
        if nuvio_on:
            self.h.nuvio_grants.replace_one(
                {"_id": "2000002"},
                {"_id": "2000002", "account_id": "11111111-1111-4111-8111-111111111111", "profile_id": "22222222-2222-4222-8222-222222222222", "profile_index": 1, "expired": False, "resume_sync_enabled": True},
                upsert=True,
            )

    def test_1_and_2_pause_threshold_and_due_at_bumps(self):
        self._enable_apps(nuvio_on=True)
        parsed = ParsedId("kitsu", "7442", 2, None)

        # 30s pause -> nothing queued
        playback_events.accept_player(self.user, "series", parsed, "pause", 30_000, 1_440_000)
        self.assertEqual(self.h.jobs.count_documents({"kind": "resume"}), 0)

        # 5:00 pause of 24:00 -> queues resume with due_at = now + 5 min
        playback_events.accept_player(self.user, "series", parsed, "pause", 300_000, 1_440_000)
        job = self.h.jobs.find_one({"kind": "resume", "state": "pending"})
        self.assertIsNotNone(job)
        self.assertEqual(job["due_at"], self.now + datetime.timedelta(minutes=5))

        # Second pause moves due_at without creating another job
        self.now += datetime.timedelta(minutes=2)
        playback_events.accept_player(self.user, "series", parsed, "pause", 420_000, 1_440_000)
        self.assertEqual(self.h.jobs.count_documents({"kind": "resume"}), 1)
        self.assertEqual(self.h.jobs.find_one({"_id": job["_id"]})["due_at"], self.now + datetime.timedelta(minutes=5))

        # Later start bumps due_at on existing pending job, and never creates a job when none exists
        self.now += datetime.timedelta(minutes=1)
        playback_events.accept_player(self.user, "series", parsed, "start", 420_000, 1_440_000)
        self.assertEqual(self.h.jobs.find_one({"_id": job["_id"]})["due_at"], self.now + datetime.timedelta(minutes=5))
        playback_events.accept_player(self.user, "series", ParsedId("kitsu", "7442", 3, None), "start", 10_000, 1_440_000)
        self.assertEqual(self.h.jobs.count_documents({"kind": "resume"}), 1)

    def test_3_stop_above_threshold_cancels_resume_and_preserves_tracker_jobs(self):
        self._enable_apps(nuvio_on=True)
        parsed = ParsedId("kitsu", "7442", 2, None)
        playback_events.accept_player(self.user, "series", parsed, "pause", 300_000, 1_440_000)
        self.assertEqual(self.h.jobs.count_documents({"kind": "resume", "state": "pending"}), 1)

        self.now += datetime.timedelta(minutes=10)
        job_ids, _ = playback_events.accept_player(self.user, "series", parsed, "stop", 1_200_000, 1_440_000)
        self.assertEqual(self.h.jobs.count_documents({"kind": "resume", "state": "pending"}), 0)
        clear_job = self.h.jobs.find_one({"kind": "resume_clear", "state": "pending"})
        self.assertIsNotNone(clear_job)
        self.assertEqual(
            sorted(j["kind"] for j in self.h.jobs.find({"_id": {"$in": job_ids}})),
            ["simkl_stop", "stop"],
        )

    async def test_4_switch_gates_queuing_targets_and_switched_off_settles(self):
        parsed = ParsedId("kitsu", "7442", 2, None)
        # Both apps off -> nothing queued
        self.h.stremio_grants.insert_one({"_id": "2000002", "expired": False, "resume_sync_enabled": False})
        self.h.nuvio_grants.insert_one({"_id": "2000002", "expired": False, "resume_sync_enabled": False})
        playback_events.accept_player(self.user, "series", parsed, "pause", 300_000, 1_440_000)
        self.assertEqual(self.h.jobs.count_documents({"kind": "resume"}), 0)

        # Nuvio only on -> only Nuvio is written
        self._enable_apps(nuvio_on=True)
        playback_events.accept_player(self.user, "series", parsed, "pause", 300_000, 1_440_000)
        self.now += datetime.timedelta(minutes=6)
        job = store.claim_job()
        profile = nuvio.Profile("22222222-2222-4222-8222-222222222222", 1, "Main", False, False)
        with (
            patch.object(resume_sync, "resolve_ids", AsyncMock(return_value=ResolvedIds("7442", None, None, None))),
            patch.object(nuvio_user_auth, "with_access", side_effect=_fake_with_access),
            patch.object(nuvio, "profiles", AsyncMock(return_value=[profile])),
            patch.object(nuvio_user_auth, "linked_profile", return_value=profile),
            patch.object(nuvio, "watch_progress", AsyncMock(return_value=[])),
            patch.object(nuvio, "push_watch_progress", AsyncMock()) as push_nuvio,
            patch.object(stremio, "datastore_put_library", AsyncMock()) as push_stremio,
        ):
            await playback_events.process_job(job)
        push_nuvio.assert_awaited_once()
        push_stremio.assert_not_called()

        # Turning off after queueing -> settles cleanly with switched_off
        parsed3 = ParsedId("kitsu", "7442", 3, None)
        playback_events.accept_player(self.user, "series", parsed3, "pause", 300_000, 1_440_000)
        self.h.nuvio_grants.update_one({"_id": "2000002"}, {"$set": {"resume_sync_enabled": False}})
        self.now += datetime.timedelta(minutes=6)
        job2 = store.claim_job()
        with (
            self.assertLogs(resume_sync._logger, level="INFO") as logs,
            patch.object(nuvio, "push_watch_progress", AsyncMock()) as push_nuvio2,
        ):
            await playback_events.process_job(job2)
        push_nuvio2.assert_not_called()
        self.assertEqual(self.h.jobs.find_one({"_id": job2["_id"]})["state"], "settled")
        self.assertTrue(any("reason=switched_off" in line for line in logs.output))

    async def test_5_nuvio_exact_rpc_shape_and_newer_in_app_skips(self):
        self._enable_apps(nuvio_on=True)
        parsed = ParsedId("kitsu", "7442", 2, None)
        playback_events.accept_player(self.user, "series", parsed, "pause", 300_000, 1_440_000)
        event_ms = int(self.now.replace(tzinfo=datetime.UTC).timestamp() * 1000)
        self.now += datetime.timedelta(minutes=6)
        job = store.claim_job()
        profile = nuvio.Profile("22222222-2222-4222-8222-222222222222", 1, "Main", False, False)

        # Exact RPC payload through nuvio._request
        mock_req = AsyncMock(return_value=None)
        with (
            patch.object(resume_sync, "resolve_ids", AsyncMock(return_value=ResolvedIds("7442", None, None, None))),
            patch.object(nuvio_user_auth, "with_access", side_effect=_fake_with_access),
            patch.object(nuvio, "profiles", AsyncMock(return_value=[profile])),
            patch.object(nuvio_user_auth, "linked_profile", return_value=profile),
            patch.object(nuvio, "watch_progress", AsyncMock(return_value=[])),
            patch.object(nuvio, "_request", mock_req),
        ):
            await playback_events.process_job(job)

        mock_req.assert_awaited_once_with(
            "POST",
            "/rest/v1/rpc/sync_push_watch_progress",
            token="tok",
            body={
                "p_profile_id": 1,
                "p_entries": [{
                    "content_id": "kitsu:7442",
                    "content_type": "series",
                    "video_id": "kitsu:7442:2",
                    "season": 1,
                    "episode": 2,
                    "position": 300000,
                    "duration": 1440000,
                    "last_watched": event_ms,
                    "progress_key": "kitsu:7442_s1e2",
                }],
            },
            expected_status=204,
        )

        # Check all newer_in_app skip conditions: newer last_watched, larger pos, within 30s, within 2m
        cases = [
            {"progress_key": "kitsu:7442_s1e2", "position": 100_000, "last_watched": event_ms + 5_000},
            {"progress_key": "kitsu:7442_s1e2", "position": 400_000, "last_watched": event_ms - 600_000},
            {"progress_key": "kitsu:7442_s1e2", "position": 280_000, "last_watched": event_ms - 600_000},
            {"progress_key": "kitsu:7442_s1e2", "position": 100_000, "last_watched": event_ms - 60_000},
        ]
        for row in cases:
            self.assertTrue(
                resume_sync._nuvio_has_newer([row], {"kitsu:7442"}, {"kitsu:7442:2"}, "kitsu:7442_s1e2", 1, 2, 300_000, event_ms),
                row,
            )

    async def test_6_stremio_updates_only_resume_fields_and_creates_missing_item(self):
        self._enable_apps(stremio_on=True)
        self.h.kitsu_cache.insert_one({
            "kitsu_id": "7442",
            "data": {"data": {"attributes": {"canonicalTitle": "Attack on Titan", "posterImage": {"large": "https://img/aot.jpg"}}}},
        })
        parsed = ParsedId("kitsu", "7442", 2, None)
        playback_events.accept_player(self.user, "series", parsed, "pause", 300_000, 1_440_000)
        self.now += datetime.timedelta(minutes=6)
        job = store.claim_job()

        existing = {
            "_id": "kitsu:7442",
            "name": "Attack on Titan",
            "type": "series",
            "removed": True,
            "temp": True,
            "_mtime": "2026-12-10T00:00:00.000Z",
            "state": {
                "lastWatched": "2026-12-10T00:00:00.000Z",
                "timeOffset": 0,
                "duration": 0,
                "video_id": None,
                "watched": "kitsu:7442:1:1:eJw=",
                "timesWatched": 1,
                "flaggedWatched": 1,
            },
        }
        snapshot = copy.deepcopy(existing)
        written = []

        async def fake_put(_k, items):
            written.extend(items)

        with (
            patch.object(resume_sync, "resolve_ids", AsyncMock(return_value=ResolvedIds("7442", "16498", None, None))),
            patch.object(stremio, "datastore_get_library", AsyncMock(return_value=[existing])),
            patch.object(stremio, "datastore_put_library", AsyncMock(side_effect=fake_put)),
        ):
            await playback_events.process_job(job)

        self.assertEqual(len(written), 1)
        item = written[0]
        self.assertFalse(item["removed"])
        self.assertFalse(item["temp"])
        self.assertEqual(item["state"]["video_id"], "kitsu:7442:2")
        self.assertEqual(item["state"]["timeOffset"], 300_000)
        self.assertEqual(item["state"]["duration"], 1_440_000)
        self.assertEqual(item["state"]["watched"], snapshot["state"]["watched"])
        self.assertEqual(item["state"]["timesWatched"], snapshot["state"]["timesWatched"])
        self.assertEqual(item["state"]["flaggedWatched"], snapshot["state"]["flaggedWatched"])

        # Missing item created with removed: False and real title + poster
        self.h.resume_writes.delete_many({})
        parsed2 = ParsedId("kitsu", "7442", 4, None)
        playback_events.accept_player(self.user, "series", parsed2, "pause", 310_000, 1_440_000)
        self.now += datetime.timedelta(minutes=6)
        job2 = store.claim_job()
        created = []
        with (
            patch.object(resume_sync, "resolve_ids", AsyncMock(return_value=ResolvedIds("7442", None, None, None))),
            patch.object(stremio, "datastore_get_library", AsyncMock(return_value=[])),
            patch.object(stremio, "datastore_put_library", AsyncMock(side_effect=lambda _k, items: created.extend(items))),
        ):
            await playback_events.process_job(job2)
        self.assertEqual(len(created), 1)
        self.assertFalse(created[0]["removed"])
        self.assertFalse(created[0]["temp"])
        self.assertEqual(created[0]["name"], "Attack on Titan")
        self.assertEqual(created[0]["poster"], "https://img/aot.jpg")
        self.assertEqual(created[0]["state"]["video_id"], "kitsu:7442:4")

    async def test_7_stremio_other_episode_newer_foreign_and_renewal_without_expire(self):
        self._enable_apps(stremio_on=True)
        parsed = ParsedId("kitsu", "7442", 2, None)
        playback_events.accept_player(self.user, "series", parsed, "pause", 300_000, 1_440_000)
        self.now += datetime.timedelta(minutes=6)

        # Different episode with newer lastWatched -> skipped with newer_in_app
        newer_other = {
            "_id": "kitsu:7442",
            "state": {"video_id": "kitsu:7442:5", "timeOffset": 10_000, "lastWatched": "2026-12-16T10:02:00.000Z"},
        }
        job1 = store.claim_job()
        with (
            self.assertLogs(resume_sync._logger, level="INFO") as logs1,
            patch.object(resume_sync, "resolve_ids", AsyncMock(return_value=ResolvedIds("7442", None, None, None))),
            patch.object(stremio, "datastore_get_library", AsyncMock(return_value=[newer_other])),
            patch.object(stremio, "datastore_put_library", AsyncMock()) as put1,
        ):
            await playback_events.process_job(job1)
        put1.assert_not_called()
        self.assertTrue(any("reason=newer_in_app" in line for line in logs1.output))

        # Two active alias copies -> skipped with stremio_foreign
        playback_events.accept_player(self.user, "series", parsed, "pause", 320_000, 1_440_000)
        self.now += datetime.timedelta(minutes=6)
        job2 = store.claim_job()
        copies = [
            {"_id": "kitsu:7442", "removed": False, "state": {}},
            {"_id": "mal:16498", "removed": False, "state": {}},
        ]
        with (
            self.assertLogs(resume_sync._logger, level="INFO") as logs2,
            patch.object(resume_sync, "resolve_ids", AsyncMock(return_value=ResolvedIds("7442", "16498", None, None))),
            patch.object(stremio, "datastore_get_library", AsyncMock(return_value=copies)),
            patch.object(stremio, "datastore_put_library", AsyncMock()) as put2,
        ):
            await playback_events.process_job(job2)
        put2.assert_not_called()
        self.assertTrue(any("reason=stremio_foreign" in line for line in logs2.output))

        # InvalidKey renews once, and failure never calls expire
        playback_events.accept_player(self.user, "series", parsed, "pause", 330_000, 1_440_000)
        self.now += datetime.timedelta(minutes=6)
        job3 = store.claim_job()
        with (
            patch.object(resume_sync, "resolve_ids", AsyncMock(return_value=ResolvedIds("7442", None, None, None))),
            patch.object(stremio, "datastore_get_library", AsyncMock(side_effect=stremio.InvalidKey())),
            patch.object(resume_sync, "renew_stremio_session", AsyncMock(return_value=None)) as renew_mock,
            patch("app.services.db.playback_grants.expire") as expire_mock,
        ):
            await playback_events.process_job(job3)
        renew_mock.assert_awaited_once()
        expire_mock.assert_not_called()
        self.assertEqual(self.h.jobs.find_one({"_id": job3["_id"]})["state"], "settled")

    async def test_8_clear_matches_tolerance_and_nuvio_is_per_episode(self):
        self._enable_apps(stremio_on=True, nuvio_on=True)
        # Seed writes for Nuvio ep 2 & ep 3 and Stremio ep 2
        self.h.resume_writes.insert_many([
            {"_id": "2000002:nuvio:kitsu:7442_s1e2", "uid": "2000002", "provider": "nuvio", "content_id": "kitsu:7442", "video_id": "kitsu:7442:2", "position_ms": 300_000},
            {"_id": "2000002:nuvio:kitsu:7442_s1e3", "uid": "2000002", "provider": "nuvio", "content_id": "kitsu:7442", "video_id": "kitsu:7442:3", "position_ms": 500_000},
            {"_id": "2000002:stremio:kitsu:7442", "uid": "2000002", "provider": "stremio", "content_id": "kitsu:7442", "video_id": "kitsu:7442:2", "position_ms": 300_000},
        ])
        profile = nuvio.Profile("22222222-2222-4222-8222-222222222222", 1, "Main", False, False)
        nuvio_rows = [
            {"progress_key": "kitsu:7442_s1e2", "video_id": "kitsu:7442:2", "position": 301_500},
            {"progress_key": "kitsu:7442_s1e3", "video_id": "kitsu:7442:3", "position": 500_000},
        ]
        # Stremio differs by 10s -> user_changed, Nuvio ep 2 within +-2s -> cleared, ep 3 stays
        stremio_item = {"_id": "kitsu:7442", "removed": False, "state": {"video_id": "kitsu:7442:2", "timeOffset": 310_000}}
        playback_events.accept_player(self.user, "series", ParsedId("kitsu", "7442", 2, None), "stop", 1_200_000, 1_440_000)
        job = store.jobs.find_one({"kind": "resume_clear", "state": "pending"})
        claimed = store.claim_job(job["_id"])
        deleted_keys = []
        with (
            self.assertLogs(resume_sync._logger, level="INFO") as logs,
            patch.object(resume_sync, "resolve_ids", AsyncMock(return_value=ResolvedIds("7442", None, None, None))),
            patch.object(nuvio_user_auth, "with_access", side_effect=_fake_with_access),
            patch.object(nuvio, "profiles", AsyncMock(return_value=[profile])),
            patch.object(nuvio_user_auth, "linked_profile", return_value=profile),
            patch.object(nuvio, "watch_progress", AsyncMock(return_value=nuvio_rows)),
            patch.object(nuvio, "delete_watch_progress", AsyncMock(side_effect=lambda _t, _p, keys: deleted_keys.extend(keys))),
            patch.object(stremio, "datastore_get_library", AsyncMock(return_value=[stremio_item])),
            patch.object(stremio, "datastore_put_library", AsyncMock()) as st_put,
        ):
            await playback_events.process_job(claimed)

        self.assertEqual(deleted_keys, ["kitsu:7442_s1e2"])
        self.assertIsNotNone(self.h.resume_writes.find_one({"_id": "2000002:nuvio:kitsu:7442_s1e3"}))
        self.assertIsNone(self.h.resume_writes.find_one({"_id": "2000002:nuvio:kitsu:7442_s1e2"}))
        self.assertIsNone(self.h.resume_writes.find_one({"_id": "2000002:stremio:kitsu:7442"}))
        st_put.assert_not_called()
        self.assertTrue(any("provider=stremio" in l and "reason=user_changed" in l for l in logs.output))

    async def test_9_lease_busy_and_still_playing_requeue_without_attempt_bump(self):
        self._enable_apps(stremio_on=True)
        parsed = ParsedId("kitsu", "7442", 2, None)

        # still_playing when state=="playing" and updated_at > now - 5m
        playback_events.accept_player(self.user, "series", parsed, "pause", 300_000, 1_440_000)
        self.now += datetime.timedelta(minutes=6)
        playback_events.accept_player(self.user, "series", parsed, "start", 305_000, 1_440_000)
        start_time = self.now
        self.h.jobs.update_one({"kind": "resume"}, {"$set": {"due_at": self.now}})
        job = store.claim_job()
        await playback_events.process_job(job)
        requeued = self.h.jobs.find_one({"_id": job["_id"]})
        self.assertEqual(requeued["state"], "pending")
        self.assertEqual(requeued["attempts"], 0)
        self.assertEqual(requeued["due_at"], start_time + datetime.timedelta(minutes=5))

        # lease_busy requeues 30s later without writing or consuming attempts
        self.h.sessions.update_one({"_id": "2000002:kitsu:7442:2"}, {"$set": {"state": "paused"}})
        self.now += datetime.timedelta(minutes=6)
        job_claimed = store.claim_job()
        with (
            patch.object(resume_sync, "resolve_ids", AsyncMock(return_value=ResolvedIds("7442", None, None, None))),
            patch.object(resume_sync, "claim_write_lease", return_value=None),
            patch.object(stremio, "datastore_put_library", AsyncMock()) as st_put,
        ):
            await playback_events.process_job(job_claimed)
        st_put.assert_not_called()
        busy_doc = self.h.jobs.find_one({"_id": job_claimed["_id"]})
        self.assertEqual(busy_doc["state"], "pending")
        self.assertEqual(busy_doc["attempts"], 0)
        self.assertEqual(busy_doc["due_at"], self.now + datetime.timedelta(seconds=30))

    async def test_10_duplicate_key_swallowed_and_post_write_requeues_once(self):
        self._enable_apps(stremio_on=True)
        parsed = ParsedId("kitsu", "7442", 2, None)
        playback_events.accept_player(self.user, "series", parsed, "pause", 300_000, 1_440_000)
        self.now += datetime.timedelta(minutes=6)
        job = store.claim_job()

        # Enqueue while claimed hits DuplicateKeyError and is swallowed
        store.enqueue_resume(
            "2000002", "kitsu:7442:2", "rev1",
            due_at=self.now + datetime.timedelta(minutes=5), event_at=self.now,
            parsed={"source": "kitsu", "id": "7442", "episode": 2, "season": None}, content_type="series", now=self.now,
        )

        # Simulate session moving while write ran -> requeues once
        existing = {"_id": "kitsu:7442", "removed": False, "temp": False, "_mtime": "2026-12-10T00:00:00.000Z", "state": {"lastWatched": "2026-12-10T00:00:00.000Z"}}
        async def bump_session_on_put(_k, _items):
            self.h.sessions.update_one(
                {"_id": "2000002:kitsu:7442:2"},
                {"$set": {"current_time": 450_000, "updated_at": self.now + datetime.timedelta(seconds=5)}},
            )

        with (
            patch.object(resume_sync, "resolve_ids", AsyncMock(return_value=ResolvedIds("7442", None, None, None))),
            patch.object(stremio, "datastore_get_library", AsyncMock(return_value=[existing])),
            patch.object(stremio, "datastore_put_library", AsyncMock(side_effect=bump_session_on_put)),
        ):
            await playback_events.process_job(job)

        requeued = self.h.jobs.find_one({"_id": job["_id"]})
        self.assertEqual(requeued["state"], "pending")
        self.assertTrue(requeued.get("post_write_requeued"))

    def test_11_library_watched_cancels_pending_and_queues_clear(self):
        self._enable_apps(nuvio_on=True)
        ep2 = ParsedId("kitsu", "7442", 2, None)
        ep3 = ParsedId("kitsu", "7442", 3, None)
        playback_events.accept_player(self.user, "series", ep2, "pause", 300_000, 1_440_000)
        playback_events.accept_player(self.user, "series", ep3, "pause", 300_000, 1_440_000)

        # Per-episode watched event cancels ep 2 only and queues ep 2 clear
        playback_events.accept_library(self.user, "series", ParsedId("kitsu", "7442", 1, None), (ep2,))
        self.assertEqual(self.h.jobs.count_documents({"kind": "resume", "state": "pending", "video": "kitsu:7442:2"}), 0)
        self.assertEqual(self.h.jobs.count_documents({"kind": "resume", "state": "pending", "video": "kitsu:7442:3"}), 1)
        self.assertEqual(self.h.jobs.count_documents({"kind": "resume_clear", "whole_show": False, "video": "kitsu:7442:2"}), 1)

        # Whole-show watched event (videos == ()) cancels ep 3 and queues whole_show clear
        playback_events.accept_library(self.user, "series", ParsedId("kitsu", "7442", 1, None), ())
        self.assertEqual(self.h.jobs.count_documents({"kind": "resume", "state": "pending"}), 0)
        self.assertEqual(self.h.jobs.count_documents({"kind": "resume_clear", "whole_show": True}), 1)

    async def test_12_preference_route_and_account_cleanup(self):
        self._enable_apps(nuvio_on=True)
        app = create_app()
        with (
            patch.object(watched_sync_route, "target_uid", return_value="2000002"),
            patch.object(watched_sync_route, "exact_user", return_value=self.user),
            patch.object(watched_sync_route, "grants", side_effect=self.h.grants_fn),
            patch.object(watched_sync_route, "owns_account", return_value=True),
            patch.object(watched_sync_route, "account_lock", return_value=MagicMock(__enter__=MagicMock(), __exit__=MagicMock(return_value=False))),
            patch("app.routes.auth.playback._same_origin", return_value=True),
        ):
            self.h.nuvio_grants.update_one({"_id": "2000002"}, {"$set": {"link_id": "lnk", "resume_sync_enabled": False}})
            async with app.test_request_context("/resume-sync/preference", method="POST", json={"provider": "nuvio", "enabled": True}):
                resp = await watched_sync_route.resume_sync_preference()
                if isinstance(resp, tuple):
                    payload = resp[0]
                else:
                    payload = json.loads(await resp.get_data(as_text=True))
                self.assertTrue(payload["ok"])
            self.assertTrue(self.h.nuvio_grants.find_one({"_id": "2000002"})["resume_sync_enabled"])

        self.h.resume_writes.insert_one({"_id": "2000002:nuvio:kitsu:7442_s1e2", "uid": "2000002"})
        with patch("app.services.db.account_cleanup.clear_accounts"):
            account_cleanup.clear_deleted_account(self.h.db, "2000002", ["2000002"])
        self.assertEqual(self.h.resume_writes.count_documents({"uid": "2000002"}), 0)

    async def test_13_playing_session_waits_then_gives_up_after_three_hours(self):
        self._enable_apps(stremio_on=True)
        parsed = ParsedId("kitsu", "7442", 2, None)
        playback_events.accept_player(self.user, "series", parsed, "pause", 300_000, 1_440_000)
        playback_events.accept_player(self.user, "series", parsed, "start", 300_000, 1_440_000)
        self.now += datetime.timedelta(minutes=20)
        self.h.jobs.update_one({"kind": "resume"}, {"$set": {"due_at": self.now}})
        job = store.claim_job()
        with patch.object(stremio, "datastore_put_library", AsyncMock()) as st_put:
            await playback_events.process_job(job)
        st_put.assert_not_called()
        doc = self.h.jobs.find_one({"_id": job["_id"]})
        self.assertEqual(doc["state"], "pending")
        self.assertEqual(doc["due_at"], self.now + datetime.timedelta(minutes=5))

        self.now += datetime.timedelta(hours=3)
        self.h.jobs.update_one({"_id": job["_id"]}, {"$set": {"due_at": self.now}})
        job = store.claim_job()
        with patch.object(stremio, "datastore_put_library", AsyncMock()) as st_put:
            await playback_events.process_job(job)
        st_put.assert_not_called()
        self.assertEqual(self.h.jobs.find_one({"_id": job["_id"]})["state"], "settled")

    async def test_14_retry_keeps_the_app_that_already_succeeded(self):
        self._enable_apps(stremio_on=True, nuvio_on=True)
        parsed = ParsedId("kitsu", "7442", 2, None)
        playback_events.accept_player(self.user, "series", parsed, "pause", 300_000, 1_440_000)
        self.now += datetime.timedelta(minutes=6)
        job = store.claim_job()
        with (
            patch.object(resume_sync, "resolve_ids", AsyncMock(return_value=ResolvedIds("7442", None, None, None))),
            patch.object(resume_sync, "_push_nuvio", AsyncMock(side_effect=nuvio.NuvioError())),
            patch.object(resume_sync, "_push_stremio", AsyncMock(return_value="write")),
        ):
            await playback_events.process_job(job)
        doc = self.h.jobs.find_one({"_id": job["_id"]})
        self.assertEqual(doc["state"], "pending")
        self.assertEqual(doc["outcomes"], {"stremio": "ok", "nuvio": "retry"})


class TestResumeJobs(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = mongomock.MongoClient()["anisync_resume_jobs"]
        self.jobs = self.db.get_collection("event_jobs")
        self.sessions = self.db.get_collection("player_sessions")

    async def test_process_job_catches_unhandled_resume_error_and_finishes(self):
        job = {"_id": "j1", "uid": "u1", "kind": "resume", "attempts": 0, "outcomes": {}, "parsed": {}}
        with (
            patch.object(store, "jobs", self.jobs),
            patch.object(resume_sync, "push_resume", AsyncMock(side_effect=TimeoutError("resolve timed out"))),
            patch.object(store, "finish_job") as finish_mock,
        ):
            await playback_events.process_job(job)
        finish_mock.assert_called_once_with(job, {}, retry=True)

        with (
            patch.object(store, "jobs", self.jobs),
            patch.object(resume_sync, "push_resume", AsyncMock(side_effect=ValueError("bad parsed"))),
            patch.object(store, "finish_job") as finish_mock2,
        ):
            await playback_events.process_job(job)
        finish_mock2.assert_called_once_with(job, {}, retry=False)

    def test_enqueue_resume_resets_stale_outcomes_and_attempts(self):
        now = DateTime.now(UTC).replace(tzinfo=None)
        resume_key = store._resume_key("u1", "kitsu:10:2", "c1")
        self.jobs.insert_one({
            "_id": "existing",
            "uid": "u1",
            "video": "kitsu:10:2",
            "kind": "resume",
            "consent": "c1",
            "state": "pending",
            "resume_key": resume_key,
            "attempts": 2,
            "outcomes": {"stremio": "ok", "nuvio": "retry"},
            "post_write_requeued": True,
        })
        with patch.object(store, "jobs", self.jobs):
            store.enqueue_resume(
                "u1", "kitsu:10:2", "c1",
                due_at=now + timedelta(minutes=5),
                event_at=now,
                parsed={"source": "kitsu", "id": "10", "season": None, "episode": 2},
                content_type="series",
                now=now,
            )
        doc = self.jobs.find_one({"_id": "existing"})
        self.assertEqual(doc["attempts"], 0)
        self.assertEqual(doc["outcomes"], {})
        self.assertFalse(doc["post_write_requeued"])

    def test_accept_player_ignores_season_zero_specials_for_resume(self):
        user = {"uid": "u1", "tracking_events_revision": "c1"}
        parsed = ParsedId(source="kitsu", id="10", season=0, episode=1)
        now = DateTime.now(UTC).replace(tzinfo=None)
        played = {
            "uid": "u1", "video": "kitsu:10:0:1", "consent": "c1", "parsed": {"source": "kitsu", "id": "10", "season": 0, "episode": 1},
            "content_type": "series", "generation": "g1", "current_time": 120_000, "duration": 1_200_000, "threshold": 80,
        }
        with (
            patch.object(store, "update_player", return_value=(played, True)),
            patch.object(store, "cancel_fallback"),
            patch.object(store, "has_resume_target", return_value=True),
            patch.object(store, "enqueue_resume") as enqueue_mock,
            patch.object(store, "utc_now", return_value=now),
        ):
            playback_events.accept_player(user, "series", parsed, "pause", 120_000, 1_200_000)
        enqueue_mock.assert_not_called()
