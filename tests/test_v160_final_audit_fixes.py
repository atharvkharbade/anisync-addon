import tests  # noqa: F401  isort: skip

import asyncio
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import httpx
import mongomock

from app.api import anilist as anilist_api
from app.api import jikan as jikan_api
from app.routes.meta import fallback as meta_fallback
from app.services import http as http_service
from app.services import playback_events, resume_sync, show_details, show_page_catalogs
from app.services.db import events as store
from app.services.progress_sync import ParsedId


class TestFallbackMetaFixes(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        meta_fallback._cache.clear()

    async def test_adult_cache_entry_does_not_leak_to_hide_adult_users(self):
        adult_payload = {
            "data": {
                "Media": {
                    "id": 999,
                    "title": {"english": "Adult Show", "romaji": "Adult Show"},
                    "isAdult": True,
                    "format": "TV",
                    "episodes": 12,
                }
            }
        }
        with patch.object(anilist_api, "_gql", AsyncMock(return_value=adult_payload)):
            shown = await meta_fallback.build_fallback_meta("anilist:999", mal_id=None, anilist_id="999", hide_adult=False)
            hidden = await meta_fallback.build_fallback_meta("anilist:999", mal_id=None, anilist_id="999", hide_adult=True)
        self.assertIsNotNone(shown)
        self.assertIsNone(hidden)

    def test_from_jikan_handles_null_aired_prop_and_from(self):
        for aired in (None, {"prop": None}, {"prop": {"from": None}}):
            with self.subTest(aired=aired):
                meta = meta_fallback._from_jikan(
                    "mal:123",
                    {"title": "Test Show", "type": "TV", "episodes": 1, "aired": aired},
                    "english",
                )
                self.assertIsNotNone(meta)
                self.assertEqual(meta["name"], "Test Show")


class TestProxyCooldownScoping(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        http_service._proxy_down_until.clear()

    async def test_proxy_error_cools_down_only_failed_host(self):
        transport = http_service.ProxyFallbackTransport(
            "http://proxy.local:8889",
            proxy_limits=httpx.Limits(),
            direct_limits=httpx.Limits(),
        )
        req_a = httpx.Request("GET", "https://dead-mirror.example/v4/anime/1")
        req_b = httpx.Request("GET", "https://graphql.anilist.co/")
        ok_resp = httpx.Response(200, request=req_b)

        proxy_calls = []

        async def fake_proxy(req):
            proxy_calls.append(req.url.host)
            if req.url.host == "dead-mirror.example":
                raise httpx.ProxyError("502 Bad Gateway")
            return ok_resp

        with (
            patch.object(transport._proxy, "handle_async_request", side_effect=fake_proxy),
            patch.object(transport._direct, "handle_async_request", AsyncMock(return_value=httpx.Response(200, request=req_a))) as direct_mock,
        ):
            await transport.handle_async_request(req_a)
            await transport.handle_async_request(req_b)
            # Host A is in cooldown (goes direct), host B still uses the proxy.
            await transport.handle_async_request(req_a)

        self.assertEqual(proxy_calls, ["dead-mirror.example", "graphql.anilist.co"])
        self.assertEqual(direct_mock.await_count, 2)


class TestUnconfiguredJikanNoCachePoison(unittest.IsolatedAsyncioTestCase):
    async def test_unconfigured_jikan_does_not_cache_empty_cast_or_person(self):
        with (
            patch.object(jikan_api, "get_jikan_endpoints", return_value=[]),
            patch.object(show_details, "_read_cache", return_value=None),
            patch.object(show_details, "_write_cache") as write_mock,
        ):
            cast = await show_details.get_mal_cast("12345")
        self.assertEqual(cast, [])
        write_mock.assert_not_called()

        with patch.object(jikan_api, "get_jikan_endpoints", return_value=[]):
            items, deferred, failed = await show_page_catalogs._fetch_mal_person_raw(999)
        self.assertEqual((items, deferred, failed), ([], False, True))


class TestResumeSyncAuditFixes(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = mongomock.MongoClient()["anisync_resume_audit"]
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
        now = datetime.now(UTC).replace(tzinfo=None)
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
        now = datetime.now(UTC).replace(tzinfo=None)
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


class TestNuvioSnapshotProfileLookup(unittest.TestCase):
    def test_load_snapshot_selects_active_profile_document(self):
        from app.services import nuvio_watched_push

        col = mongomock.MongoClient()["anisync_nuvio_snap"]["nuvio_watched_snapshots"]
        grant = {"_id": "u1", "account_id": "acc1"}
        with patch.object(nuvio_watched_push, "_snapshots", return_value=col):
            nuvio_watched_push._save_snapshot(grant, 1, 10, {("kitsu:1", 1, 1): "series"})
            nuvio_watched_push._save_snapshot(grant, 2, 25, {("kitsu:2", 1, 1): "series"})
            snap1 = nuvio_watched_push._load_snapshot(grant, 1)
            snap2 = nuvio_watched_push._load_snapshot(grant, 2)
        self.assertEqual(snap1["profile"], 1)
        self.assertEqual(snap1["cursor"], 10)
        self.assertEqual(snap2["profile"], 2)
        self.assertEqual(snap2["cursor"], 25)


if __name__ == "__main__":
    unittest.main()
