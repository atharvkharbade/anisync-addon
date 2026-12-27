import tests  # noqa: F401  isort: skip

import asyncio
import unittest
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
import mongomock
from quart import Quart

from app.lib.episode_release import ReleaseDate, schedule_overrides
from app.routes import meta
from app.routes.meta.stremio import _episode_release_date, map_kitsu_to_stremio
from app.services import animeschedule as schedule
from app.services import dub_service
from config import Config

NOW = datetime(2040, 1, 16, 16, tzinfo=UTC)
WEEK = schedule._week_start(NOW)
MAPPINGS = {"show": {"mal_id": "42"}, "other": {"mal_id": "42"}}


def row(episode=3, *, at=NOW, route="show", air_type="raw", delayed=False, until=None, first=None):
    return schedule.parse_timetable_entry({
        "route": route, "episodeNumber": episode, "episodeDate": at.isoformat(), "airType": air_type,
        "airingStatus": "delayed-air" if delayed else "unaired", "delayedUntil": until,
        "subtractedEpisodeNumber": first,
    })


def payload(count=3, status="current"):
    return {"data": {"id": "42", "attributes": {
        "subtype": "tv", "status": status, "episodeCount": count,
        "canonicalTitle": "Test anime", "startDate": "2040-01-01",
    }}}


class TestAniZip(unittest.TestCase):
    def test_exact_timestamp_with_date_fallback_and_timezone(self):
        cases = [
            ("2026-01-09", "2026-01-08T15:30:00Z", "2026-01-08T15:30:00+00:00", True),
            ("2026-01-09", "2026-01-07T15:30:00Z", "2026-01-09T00:00:00+00:00", False),
            (None, "2026-01-08T15:30:00Z", "2026-01-08T15:30:00+00:00", True),
            ("2026-01-09", "invalid", "2026-01-09T00:00:00+00:00", False),
        ]
        for fallback, time, expected, exact in cases:
            with self.subTest(fallback=fallback, time=time):
                release = _episode_release_date(fallback, time)
                self.assertEqual((release.at.isoformat(), release.exact), (expected, exact))

    def test_order_uses_full_time_only_when_both_values_are_exact(self):
        anizp = {"episodes": {
            "1": {"airDateUtc": "2040-01-08T16:00:00Z"},
            "2": {"airDateUtc": "2040-01-08T15:00:00Z"},
            "3": {"airDateUtc": "2040-01-08T16:00:00Z"},
            "4": {"airdate": "2040-01-08"},
        }}
        result = map_kitsu_to_stremio(payload(4), "kitsu:42", anizp_data=anizp)
        self.assertEqual([v["released"] for v in result["videos"]], [
            "2040-01-08T16:00:00Z", None, "2040-01-08T16:00:00Z", "2040-01-08T00:00:00Z",
        ])

    def test_unreleased_date_today_survives_but_earlier_instant_does_not(self):
        class Frozen(datetime):
            @classmethod
            def now(cls, tz=None):
                return NOW

        anizp = {"episodes": {
            "1": {"airDateUtc": (NOW - timedelta(hours=1)).isoformat()},
            "2": {"airdate": NOW.date().isoformat()},
        }}
        with patch("app.routes.meta.stremio.datetime", Frozen):
            result = map_kitsu_to_stremio(payload(2, "upcoming"), "kitsu:42", anizp_data=anizp)
        self.assertEqual([v["released"] for v in result["videos"]], [None, "2040-01-16T00:00:00Z"])


class TestScheduleEvidence(unittest.TestCase):
    def test_numbering_evidence_and_neighbour(self):
        dates = {
            1: ReleaseDate(NOW - timedelta(weeks=2)), 2: ReleaseDate(NOW - timedelta(weeks=1)),
            3: ReleaseDate(NOW), 4: ReleaseDate(NOW + timedelta(weeks=1)),
        }
        anchor = row(2, at=dates[2].at)
        shifted = row(3, at=dates[4].at)
        self.assertNotIn(3, schedule_overrides(anchor + shifted, dates, NOW))
        batch = row(4, at=dates[4].at, first=3)
        self.assertIn(3, schedule_overrides(anchor + batch, dates, NOW))
        moved = row(3, at=NOW + timedelta(days=3))
        self.assertNotIn(3, schedule_overrides(moved, dates, NOW))
        self.assertIn(3, schedule_overrides(anchor + moved, dates, NOW))
        dates[3] = None
        self.assertIn(3, schedule_overrides(anchor + moved, dates, NOW))
        self.assertNotIn(3, schedule_overrides(anchor + moved, {1: dates[1], 2: dates[2]}, NOW))

    def test_premiere_and_contradiction(self):
        start = NOW - timedelta(weeks=3)
        dates = {1: ReleaseDate(start), 2: ReleaseDate(start + timedelta(weeks=1)), 3: None, 4: None, 5: None}
        candidates = [
            {**doc, "premiere": start} for doc in row(4) + row(5, at=NOW + timedelta(weeks=1))
        ]
        self.assertIn(4, schedule_overrides(candidates, dates, NOW))
        self.assertNotIn(5, schedule_overrides(candidates, dates, NOW))
        contradicted = candidates + row(2, at=start + timedelta(days=10))
        self.assertNotIn(4, schedule_overrides(contradicted, dates, NOW))

    def test_earliest_of_broadcast_and_sub_and_route_conflict(self):
        dates = {1: ReleaseDate(NOW, False)}
        rows = row(1) + row(1, at=NOW - timedelta(hours=4), air_type="sub")
        expected_sub = NOW - timedelta(hours=4)
        self.assertEqual(schedule_overrides(rows, dates, NOW)[1][0].at, expected_sub)
        later_sub = row(1) + row(1, at=NOW + timedelta(hours=1), air_type="sub")
        self.assertEqual(schedule_overrides(later_sub, dates, NOW)[1][0].at, NOW)
        self.assertEqual(schedule_overrides(rows[1:], dates, NOW)[1][0].at, expected_sub)
        self.assertNotIn(1, schedule_overrides(rows[:1] + row(1, route="other", at=NOW - timedelta(hours=15)), dates, NOW))
        dates = {1: ReleaseDate(NOW - timedelta(weeks=2)), 2: ReleaseDate(NOW - timedelta(weeks=1)), 3: ReleaseDate(NOW, False)}
        nearest = row(2, at=dates[2].at) + row(3)
        less_near = row(1, route="other", at=dates[1].at) + row(3, route="other", at=NOW - timedelta(hours=4))
        self.assertEqual(schedule_overrides(nearest + less_near, dates, NOW)[3][0].at, NOW)

    def test_known_delay_is_not_the_previous_episode_date(self):
        anchor = NOW - timedelta(weeks=2)
        early_next = NOW
        resume = NOW + timedelta(days=3)
        anizp = {"episodes": {
            "1": {"airdate": anchor.date().isoformat()},
            "2": {"airdate": (NOW - timedelta(days=7)).date().isoformat()},
            "3": {"airdate": early_next.date().isoformat()},
        }}
        rows = row(1, at=anchor) + row(2, delayed=True, at=NOW, until=resume.isoformat())
        result = map_kitsu_to_stremio(payload(), "kitsu:42", anizp_data=anizp, episode_schedule=rows)
        self.assertEqual(result["videos"][1]["released"], "2040-01-19T00:00:00Z")
        self.assertEqual(result["videos"][2]["released"], "2040-01-16T00:00:00Z")



class TestScheduleStorage(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().db
        self.enterContext(patch.object(schedule, "db", self.db))
        schedule._ensure_indexes()

    def test_timetable_parsing_and_new_year(self):
        self.assertEqual(len(row(12, first=7)), 6)
        self.assertEqual(row(12, first=13), [])
        self.assertEqual(row(27, first=1), [])
        self.assertEqual(row(False), [])
        self.assertIsNone(row(2, delayed=True, until="0001-01-01T00:00:00Z")[0]["until"])
        self.assertEqual(schedule.parse_timetable_entry({
            "route": "show", "airType": "raw", "episodeNumber": 1, "episodeDate": NOW.isoformat(),
            "delayedFrom": (NOW - timedelta(days=1)).isoformat(),
            "delayedUntil": (NOW + timedelta(days=1)).isoformat(),
        }), [])
        (_, previous), _, (_, params) = schedule.timetable_requests(datetime(2025, 12, 23, tzinfo=UTC))
        self.assertEqual(params, {"week": 1, "year": 2026, "tz": "UTC"})
        self.assertEqual(previous, {"week": 51, "year": 2025, "tz": "UTC"})
        (_, previous), _, _ = schedule.timetable_requests(datetime(2026, 1, 6, tzinfo=UTC))
        self.assertEqual(previous, {"week": 1, "year": 2026, "tz": "UTC"})

    def test_fribb_and_direct_mapping(self):
        self.db.fribb_mappings.insert_one({"anilist_id": "8", "mal_id": "42"})
        self.assertEqual(schedule._route_mapping({"websites": {"aniList": "anilist.co/anime/8/A"}}, NOW)["mal_id"], "42")
        self.assertEqual(schedule._route_mapping({"websites": {"mal": "myanimelist.net/anime/7/A"}}, NOW)["mal_id"], "7")
        self.assertIsNone(schedule._route_mapping({"websites": {}}, NOW)["mal_id"])

    def test_reconcile_one_successful_week_and_replace_delay(self):
        second = WEEK + timedelta(days=8)
        schedule._store_timetables(
            row(1) + row(2) + row(3, at=second) + row(1, route="other") + row(4, delayed=True),
            [WEEK, WEEK + timedelta(weeks=1)], MAPPINGS, NOW,
        )
        schedule._store_timetables(
            row(2, at=second) + row(5, air_type="dub"), [WEEK], MAPPINGS, NOW + timedelta(hours=1),
        )
        docs = {doc["episode"]: doc for doc in self.db.animeschedule_episodes.find()}
        self.assertEqual(set(docs), {1, 2, 3, 4})
        self.assertTrue(docs[1]["evidence_only"])
        self.assertEqual(docs[2]["at"], second.replace(tzinfo=None))
        self.assertEqual(docs[4]["kind"], "delayed")
        self.assertEqual(self.db.animeschedule_dub_ids.distinct("mal_id"), [42])
        schedule._store_timetables(row(4, at=second), [WEEK], MAPPINGS, NOW + timedelta(hours=2))
        self.assertEqual(self.db.animeschedule_episodes.find_one({"episode": 4})["kind"], "time")

    def test_storage_keeps_parallel_routes_and_batch_bounds(self):
        schedule._store_timetables(row(12, first=7) + row(12, route="other"), [WEEK], MAPPINGS, NOW)
        self.assertEqual(self.db.animeschedule_episodes.count_documents({}), 7)
        doc = self.db.animeschedule_episodes.find_one({"episode": 7})
        self.assertEqual((doc["batch_start"], doc["batch_end"], doc["batch"]), (7, 12, True))


class TestScheduleLoop(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().db
        self.enterContext(patch.object(schedule, "db", self.db))
        self.enterContext(patch.object(Config, "ANIMESCHEDULE_TOKEN", "test-token"))

    async def test_route_pacing_cap_and_refresh(self):
        self.db.animeschedule_routes.insert_many([
            {"route": "fresh", "mal_id": None, "fetched_at": NOW},
            {"route": "stale", "mal_id": "42", "fetched_at": NOW - timedelta(days=30)},
        ])
        response = ({"websites": {"mal": "myanimelist.net/anime/42/Example"}}, 100)
        with (
            patch.object(schedule, "_fetch", AsyncMock(return_value=response)) as fetch,
            patch.object(schedule.asyncio, "sleep", AsyncMock()) as sleep,
        ):
            routes = ["fresh"] + [f"route-{index:03d}" for index in range(101)]
            await schedule._resolve_routes(None, routes, NOW, 120, AsyncMock())
            self.assertEqual(fetch.await_count, 100)
            self.assertEqual(sleep.await_count, 99)
            sleep.assert_awaited_with(0.6)
            fetch.reset_mock()
            fetch.side_effect = [({}, 9)]
            await schedule._resolve_routes(None, ["stale", "fresh"], NOW, 120, AsyncMock())
            fetch.assert_awaited_once_with(None, "/anime/stale")
        self.assertIsNone(self.db.animeschedule_routes.find_one({"route": "stale"})["mal_id"])

    async def test_no_token_and_concurrent_lease(self):
        with patch.object(schedule, "get_client") as client:
            with patch.object(Config, "ANIMESCHEDULE_TOKEN", ""):
                await schedule.sync_animeschedule()
            self.assertEqual(self.db.list_collection_names(), [])
            owner = schedule.claim_write_lease(schedule.SYNC_KEY, collection=self.db.animeschedule_meta)
            self.assertIsNotNone(owner)
            await schedule.sync_animeschedule()
            client.assert_not_called()

    async def test_only_one_sync_attempt_per_hour(self):
        with (
            patch.object(schedule, "get_client", return_value=Mock()),
            patch.object(schedule, "_fetch", AsyncMock(return_value=([], 120))) as fetch,
        ):
            await asyncio.gather(schedule.sync_animeschedule(), schedule.sync_animeschedule())
            await schedule.sync_animeschedule()
            self.assertEqual(fetch.await_count, 3)


class TestSchedulePayload(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.app = Quart(__name__)
        self.app.register_blueprint(meta.meta_bp)
        self.db = mongomock.MongoClient().db
        self.user = {}
        self.status = "current"
        self.kitsu = payload()
        self.anizp = {}
        self.enterContext(patch.object(schedule, "db", self.db))
        self.enterContext(patch.object(Config, "ANIMESCHEDULE_TOKEN", "test-token"))
        schedule._ensure_indexes()

    async def get_meta(self, *, anilist=None, degraded=False):
        self.kitsu["data"]["attributes"]["status"] = self.status
        access = SimpleNamespace(user=self.user, legacy=False, notice_only=False, has_notice=False)
        with ExitStack() as stack:
            for name, value in {
                "resolve_install": access, "is_valid_user_id": True,
                "resolve_external_ids": (None, None, None, False),
            }.items():
                stack.enter_context(patch.object(meta, name, return_value=value))
            for name, value in {
                "resolve": ("42", "42"), "fetch_kitsu_meta": self.kitsu,
                "fetch_provider_overrides": (None, anilist),
                "get_show_details": {},
            }.items():
                stack.enter_context(patch.object(meta, name, AsyncMock(return_value=value)))
            stack.enter_context(patch.object(meta, "fetch_anizp_metadata", AsyncMock(
                return_value=self.anizp, side_effect=TimeoutError if degraded else None,
            )))
            read = stack.enter_context(patch.object(meta, "get_episode_schedule", wraps=schedule.get_episode_schedule))
            response = await self.app.test_client().get("/test/meta/series/kitsu:42.json")
            return await response.get_json(), response.headers.get("Cache-Control"), read.call_args_list

    async def test_cache_on_miss_and_shorter_existing_policies(self):
        self.user["uid"] = "release-test"
        for status, anilist, degraded, personalized, duration, reads in (
            ("current", None, False, False, (1800, 600), 1),
            ("unknown", {"status": "RELEASING"}, False, False, (1800, 600), 1),
            ("upcoming", None, True, False, (300, 600), 1),
            ("current", None, False, True, (60, 120), 1),
            ("finished", None, False, False, (86400, 604800), 0),
        ):
            with self.subTest(status=status, degraded=degraded, personalized=personalized):
                self.status = status
                self.user["skip_recap_episodes"] = personalized
                with patch("app.services.db.get_jikan_episode_flags", return_value={"recap": False, "filler": False}):
                    body, cache, calls = await self.get_meta(anilist=anilist, degraded=degraded)
                self.assertTrue(body["meta"]["videos"])
                self.assertIn(f"max-age={duration[0]}, stale-while-revalidate={duration[1]}", cache)
                self.assertEqual(len(calls), reads)

    async def test_reconfirmed_delay_still_appears_after_anchor_would_expire(self):
        marker = row(2, delayed=True, at=NOW)
        anchor_time = NOW - timedelta(weeks=1)
        self.anizp = {"episodes": {
            "1": {"airdate": anchor_time.date().isoformat()},
            "2": {"airdate": NOW.date().isoformat()},
            "3": {"airdate": (NOW + timedelta(weeks=1)).date().isoformat()},
        }}
        schedule._store_timetables(row(1, at=anchor_time) + marker, [WEEK], MAPPINGS, NOW)
        for days in (7, 14, 21, 28, 35):
            later = NOW + timedelta(days=days)
            schedule._store_timetables(marker, [schedule._week_start(later)], MAPPINGS, later)
            self.db.animeschedule_episodes.delete_many({"expire_at": {"$lte": later}})
        class AdvancedClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return later

        with (
            patch.object(schedule, "datetime", AdvancedClock),
            patch("app.routes.meta.stremio.datetime", AdvancedClock),
        ):
            body, _, calls = await self.get_meta()
        video = body["meta"]["videos"][1]
        self.assertTrue(video["title"].startswith("[Delayed] "))
        self.assertNotIn("released", video)
        self.assertEqual(body["meta"]["videos"][2]["released"], "2040-01-23T00:00:00Z")
        self.assertEqual(len(calls), 1)

        expiry = self.db.animeschedule_episodes.find_one({"episode": 1})["expire_at"]
        schedule._store_timetables(row(2, at=later + timedelta(days=1)), [], MAPPINGS, later + timedelta(hours=1))
        self.assertEqual(self.db.animeschedule_episodes.find_one({"episode": 1})["expire_at"], expiry)

    async def test_marker_without_evidence_ages_out(self):
        schedule._store_timetables(row(2, delayed=True), [WEEK], MAPPINGS, NOW)
        schedule._store_timetables([], [WEEK], MAPPINGS, NOW + timedelta(hours=1))
        self.assertEqual(self.db.animeschedule_episodes.count_documents({"kind": "delayed"}), 1)
        self.anizp = {"episodes": {"2": {"airdate": NOW.date().isoformat()}}}
        body, _, _ = await self.get_meta()
        self.assertEqual(body["meta"]["videos"][1]["released"], "2040-01-16T00:00:00Z")
        self.db.animeschedule_episodes.delete_many({"expire_at": {"$lte": NOW + timedelta(days=14)}})
        self.assertEqual(self.db.animeschedule_episodes.count_documents({"kind": "delayed"}), 0)


class TestDubCoverage(unittest.IsolatedAsyncioTestCase):
    async def test_english_union_across_cache_and_fetch_paths(self):
        db = mongomock.MongoClient().db
        db.animeschedule_dub_ids.insert_one({"mal_id": 42})
        fresh = datetime.now(UTC) + timedelta(days=1)
        response = httpx.Response(200, json={"dubbed": [17]})
        with (
            patch.object(dub_service, "db", db),
            patch.object(dub_service, "_MEMORY_DUB_CACHE", {}),
            patch.object(dub_service, "_SCHEDULE_DUB_CACHE", None),
            patch.object(Config, "ANIMESCHEDULE_TOKEN", "test-token"),
            patch.object(dub_service, "get_client", return_value=Mock(get=AsyncMock(return_value=response))) as client,
        ):
            self.assertEqual(await dub_service.get_dubbed_mal_ids(force_refresh=True), {17, 42})
            self.assertEqual(await dub_service.get_dubbed_mal_ids(), {17, 42})
            self.assertEqual(db.dubbed_cache.find_one({"language": "english"})["mal_ids"], [17])
            self.assertEqual(db.animeschedule_dub_ids.distinct("mal_id"), [42])

            dub_service._MEMORY_DUB_CACHE.clear()
            db.dubbed_cache.update_one({"language": "english"}, {"$set": {"expires_at": fresh, "mal_ids": [18]}})
            self.assertEqual(await dub_service.get_dubbed_mal_ids(), {18, 42})

            client.return_value.get.return_value = httpx.Response(503)
            self.assertEqual(await dub_service.get_dubbed_mal_ids(force_refresh=True), {18, 42})
            db.dubbed_cache.delete_many({})
            self.assertEqual(await dub_service.get_dubbed_mal_ids(force_refresh=True), {42})
            self.assertEqual(await dub_service.get_dubbed_mal_ids("french", force_refresh=True), set())
            with patch.object(Config, "ANIMESCHEDULE_TOKEN", ""):
                self.assertEqual(await dub_service.get_dubbed_mal_ids(force_refresh=True), set())


class TestReleaseTimeSettings(unittest.IsolatedAsyncioTestCase):
    async def test_release_time_choice_is_gone(self):
        from werkzeug.datastructures import MultiDict

        from app.routes.ui import config_form

        user = {"uid": "demo", "is_guest": True, "manifest_token": "local-test", "allow_legacy_uid": False}
        with (
            patch.object(config_form, "_save_preferences", side_effect=lambda original, draft, *args: (draft, 200)),
            patch.object(config_form, "invalidate_user_watchlist_cache"),
        ):
            await config_form.handle_configure_form(user, MultiDict({"release_time_source": "broadcast"}))
        self.assertNotIn("release_time_source", user)
        self.assertNotIn("release_time_source", config_form._PREFERENCE_FIELDS)