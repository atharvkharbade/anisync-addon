import tests  # noqa: F401  isort: skip

import asyncio
import datetime as dt
import unittest
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
import mongomock
from quart import Quart

import app.routes.meta as meta_route
import app.routes.meta.fetchers as fetchers
from app.lib.episode_release import ReleaseDate, schedule_overrides
from app.routes import meta
from app.routes.meta.stremio import _episode_release_date, map_kitsu_to_stremio
from app.services import animeschedule as schedule
from app.services import dub_service
from app.services.episode_skip import SkipOptions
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


def _kitsu_payload(
    *,
    kitsu_id: str = "42",
    status: str = "finished",
    subtype: str = "tv",
    yt_id: str | None = None,
    ep_count: int = 2,
    episodes: list[dict] | None = None,
) -> dict:
    attrs = {
        "canonicalTitle": "Cowboy Bebop",
        "titles": {"en": "Cowboy Bebop"},
        "synopsis": "Space bounty hunters.",
        "status": status,
        "subtype": subtype,
        "episodeCount": ep_count,
        "startDate": "2025-01-01",
        "posterImage": {"original": "https://img.example/poster.jpg"},
        "coverImage": {"original": "https://img.example/cover.jpg"},
    }
    if yt_id is not None:
        attrs["youtubeVideoId"] = yt_id
    included = episodes if episodes is not None else [
        {
            "id": str(i),
            "type": "episodes",
            "attributes": {"number": i, "canonicalTitle": f"Episode {i}", "airdate": f"2025-01-0{i}"},
        }
        for i in range(1, ep_count + 1)
    ]
    return {"data": {"id": kitsu_id, "type": "anime", "attributes": attrs}, "included": included}


class TestReleaseTimesAndFreshness(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().db
        fetchers._inflight.clear()
        self.enterContext(patch("app.services.db.db", self.db))

    def test_release_times_collection_from_mapper(self):
        now = dt.datetime.now(dt.UTC)
        kitsu = _kitsu_payload(
            ep_count=4,
            episodes=[
                {"id": "1", "type": "episodes", "attributes": {"number": 1, "airdate": "2026-01-01"}},
                {"id": "2", "type": "episodes", "attributes": {"number": 2, "airdate": "2026-01-08"}},
                {"id": "3", "type": "episodes", "attributes": {"number": 3, "airdate": "2026-01-15"}},
                {"id": "4", "type": "episodes", "attributes": {"number": 4, "airdate": "2026-01-22"}},
            ],
        )
        anizp = {
            "episodes": {
                "1": {"airdate": "2026-01-01", "airDateUtc": "2026-01-01T00:00:00Z"},  # exact midnight -> kept
                "2": {"airdate": "2026-01-08"},  # date-only -> ignored
                "3": {"airdate": "2026-01-15", "airDateUtc": "2026-01-20T12:00:00Z"},  # > 1 day from baseline -> ignored
                "4": {"airdate": "2026-01-22", "airDateUtc": "2026-01-22T15:00:00Z"},  # delayed via schedule -> ignored
            }
        }
        schedule_rows = [
            {
                "route": "r1",
                "air_type": "raw",
                "episode": 4,
                "kind": "delayed",
                "at": now,
                "premiere": dt.datetime(2026, 1, 1, 0, 0, tzinfo=dt.UTC),
            },
            # Unanchored/evidence_only row rejected
            {
                "route": "r1",
                "air_type": "raw",
                "episode": 2,
                "kind": "time",
                "evidence_only": True,
                "at": dt.datetime(2026, 1, 8, 12, 0, tzinfo=dt.UTC),
            },
        ]
        # Give episode 1 as filler and hide filler episodes; ep 1 exact midnight should still be collected!
        # Also anchor episode 4 so delay is accepted: ep 3 raw time in schedule
        schedule_rows.append(
            {
                "route": "r1",
                "air_type": "raw",
                "episode": 3,
                "kind": "time",
                "at": dt.datetime(2026, 1, 15, 10, 0, tzinfo=dt.UTC),
            }
        )
        collected = []
        meta_obj = map_kitsu_to_stremio(
            kitsu,
            "kitsu:42",
            anizp_data=anizp,
            mal_id="42",
            afl_types={1: "filler", 2: "canon", 3: "canon", 4: "canon"},
            skip_options=SkipOptions(filler=True),
            episode_schedule=schedule_rows,
            release_times=collected,
        )
        self.assertNotIn(1, [v["episode"] for v in meta_obj["videos"]])
        self.assertEqual(
            collected,
            [
                dt.datetime(2026, 1, 1, 0, 0, tzinfo=dt.UTC),
                dt.datetime(2026, 1, 15, 10, 0, tzinfo=dt.UTC),
            ],
        )

    async def test_page_cache_tiers_and_clock_driven_kitsu_refresh(self):
        app = Quart(__name__)
        app.register_blueprint(meta_route.meta_bp)
        now = dt.datetime(2026, 11, 30, 12, 0, 0, tzinfo=dt.UTC)
        user = {"uid": "u_cache", "cast_source": "off"}
        access = SimpleNamespace(user=user, legacy=False, notice_only=False, has_notice=False)

        async def call_route(*, status="current", release_times=None, subtype="tv", kitsu_stale=False, al_data=None, personalized=False):
            user["skip_recap_episodes"] = personalized
            kitsu = _kitsu_payload(status=status, subtype=subtype, yt_id="abcDEF12345")

            def fake_map(*args, release_times=None, **kwargs):
                if release_times is not None and _rts:
                    release_times.extend(_rts)
                return {
                    "id": "kitsu:42",
                    "name": "Test",
                    "type": "movie" if subtype == "movie" else "series",
                    "videos": [{"id": "kitsu:42:1", "title": "Ep 1", "episode": 1, "season": 1}],
                }

            _rts = list(release_times or [])

            async def fake_kitsu(*_a, **_kw):
                if kitsu_stale:
                    fetchers._mark_stale("kitsu")
                return kitsu

            with ExitStack() as stack:
                stack.enter_context(patch.object(meta_route, "resolve_install", return_value=access))
                stack.enter_context(patch.object(meta_route, "is_valid_user_id", return_value=True))
                stack.enter_context(patch.object(meta_route, "resolve_external_ids", return_value=(None, None, None, subtype == "movie")))
                stack.enter_context(patch.object(meta_route, "resolve", AsyncMock(return_value=("42", "42"))))
                stack.enter_context(patch.object(meta_route, "fetch_kitsu_meta", side_effect=fake_kitsu))
                stack.enter_context(patch.object(meta_route, "fetch_anizp_metadata", AsyncMock(return_value={})))
                stack.enter_context(patch.object(meta_route, "fetch_provider_overrides", AsyncMock(return_value=(None, al_data))))
                stack.enter_context(patch.object(meta_route, "map_kitsu_to_stremio", side_effect=fake_map))
                stack.enter_context(patch.object(meta_route, "get_show_details", AsyncMock(return_value={})))
                fake_dt = Mock(wraps=dt.datetime)
                fake_dt.now.return_value = now
                stack.enter_context(patch.object(meta_route, "datetime", fake_dt))
                resp = await app.test_client().get("/tok/meta/series/kitsu:42.json")
                return resp.headers.get("Cache-Control", "")

        # 1. Next airing in 20 min -> 1320
        cc = await call_route(release_times=[now + dt.timedelta(minutes=20)])
        self.assertIn("max-age=1320, stale-while-revalidate=600", cc)

        # 2. 30 min after exact airtime -> 300
        cc = await call_route(release_times=[now - dt.timedelta(minutes=30)])
        self.assertIn("max-age=300, stale-while-revalidate=600", cc)

        # 3. Airing series with next airtime 3 days away -> 1800
        cc = await call_route(release_times=[now + dt.timedelta(days=3)])
        self.assertIn("max-age=1800, stale-while-revalidate=600", cc)

        # 4. Finished show with far-off time -> unchanged
        cc = await call_route(status="finished", release_times=[now + dt.timedelta(days=3)])
        self.assertIn("max-age=86400, stale-while-revalidate=604800", cc)

        # 5. Airing show with no known time -> 1800
        cc = await call_route(status="current", release_times=[])
        self.assertIn("max-age=1800, stale-while-revalidate=600", cc)

        # 6. Personalized stays 60
        cc = await call_route(status="current", release_times=[now - dt.timedelta(minutes=10)], personalized=True)
        self.assertIn("max-age=60, stale-while-revalidate=120", cc)

        # 7. Movie and finished show with expired Kitsu -> unchanged
        cc = await call_route(status="finished", subtype="movie", kitsu_stale=True)
        self.assertIn("max-age=86400, stale-while-revalidate=604800", cc)
        cc = await call_route(status="finished", subtype="tv", kitsu_stale=True)
        self.assertIn("max-age=86400, stale-while-revalidate=604800", cc)

        # 8. Finished series with exact time 3 days away and expired Kitsu -> unchanged
        cc = await call_route(status="finished", release_times=[now + dt.timedelta(days=3)], kitsu_stale=True)
        self.assertIn("max-age=86400, stale-while-revalidate=604800", cc)

    async def test_kitsu_ttl_and_clock_driven_refresh(self):
        clock = [dt.datetime(2026, 11, 30, 12, 0, 0)]
        self.enterContext(patch.object(fetchers, "_now_naive_utc", side_effect=lambda: clock[0]))

        # Check TTLs per status
        for kid, status, expected_td in (
            ("101", "current", dt.timedelta(minutes=30)),
            ("102", "unreleased", dt.timedelta(hours=2)),
            ("103", "finished", dt.timedelta(days=7)),
        ):
            client = AsyncMock()
            client.get.return_value = httpx.Response(200, json=_kitsu_payload(kitsu_id=kid, status=status))
            with patch.object(fetchers, "get_client", return_value=client):
                await fetchers.fetch_kitsu_meta(kid)
            doc = self.db.kitsu_meta_cache.find_one({"kitsu_id": kid})
            self.assertEqual(doc["expires_at"] - doc["updated_at"], expected_td)

        # Legacy 2-hour expires_at with 45-minute-old updated_at enters serve-stale-then-refresh
        self.db.kitsu_meta_cache.update_one(
            {"kitsu_id": "200"},
            {
                "$set": {
                    "kitsu_id": "200",
                    "status": "current",
                    "data": _kitsu_payload(kitsu_id="200", status="current", ep_count=1),
                    "updated_at": clock[0] - dt.timedelta(minutes=45),
                    "expires_at": clock[0] + dt.timedelta(minutes=75),
                    "purge_at": clock[0] + dt.timedelta(days=30),
                }
            },
            upsert=True,
        )
        refreshed = _kitsu_payload(kitsu_id="200", status="current", ep_count=2)
        client = AsyncMock()
        client.get.return_value = httpx.Response(200, json=refreshed)
        app = Quart(__name__)
        app.register_blueprint(meta_route.meta_bp)
        access = SimpleNamespace(user={"uid": "u_clk", "cast_source": "off"}, legacy=False, notice_only=False, has_notice=False)
        with ExitStack() as stack:
            stack.enter_context(patch.object(fetchers, "get_client", return_value=client))
            stack.enter_context(patch.object(meta_route, "resolve_install", return_value=access))
            stack.enter_context(patch.object(meta_route, "is_valid_user_id", return_value=True))
            stack.enter_context(patch.object(meta_route, "resolve_external_ids", return_value=(None, None, None, False)))
            stack.enter_context(patch.object(meta_route, "resolve", AsyncMock(return_value=(None, None))))
            stack.enter_context(patch.object(meta_route, "fetch_provider_overrides", AsyncMock(return_value=(None, None))))

            # Request gets expired copy (1 episode) -> 300s cache, background refresh runs
            r1 = await app.test_client().get("/tok/meta/series/kitsu:200.json")
            self.assertIn("max-age=300", r1.headers.get("Cache-Control", ""))
            self.assertEqual(len((await r1.get_json())["meta"]["videos"]), 1)
            await asyncio.sleep(0.05)

            # Next request gets refreshed 2-episode list
            r2 = await app.test_client().get("/tok/meta/series/kitsu:200.json")
            self.assertEqual(len((await r2.get_json())["meta"]["videos"]), 2)

    async def test_anizp_freshness_rules_and_route(self):
        clock = [dt.datetime(2026, 11, 30, 12, 0, 0)]
        self.enterContext(patch.object(fetchers, "_now_naive_utc", side_effect=lambda: clock[0]))

        airing_data = {
            "mappings": {"anilist_id": 500, "mal_id": 600},
            "episodes": {"1": {"airdate": "2026-11-20", "title": {"en": "Old Ep"}}},
        }
        updated_airing = {
            "mappings": {"anilist_id": 500, "mal_id": 600},
            "episodes": {"1": {"airdate": "2026-11-20", "title": {"en": "New Ep"}}},
        }
        # Store 7h-old airing record with 30-day expires_at
        self.db.anizp_meta_cache.insert_one(
            {
                "key": "al_500",
                "data": airing_data,
                "updated_at": clock[0] - dt.timedelta(hours=7),
                "expires_at": clock[0] + dt.timedelta(days=29),
            }
        )

        # Route level: refresh outlasts route budget -> mapper gets cached data, bg writes new data, response max-age=300
        gate = asyncio.Event()

        async def slow_anizp(*_a, **_kw):
            await gate.wait()
            return httpx.Response(200, json=updated_airing)

        client = AsyncMock()
        client.get.side_effect = slow_anizp
        app = Quart(__name__)
        app.register_blueprint(meta_route.meta_bp)
        user = {"uid": "u_az", "cast_source": "off"}
        access = SimpleNamespace(user=user, legacy=False, notice_only=False, has_notice=False)
        finished_kitsu = _kitsu_payload(kitsu_id="500", status="finished", ep_count=1, yt_id="abcDEF12345")

        with ExitStack() as stack:
            stack.enter_context(patch.object(fetchers, "get_client", return_value=client))
            stack.enter_context(patch.object(meta_route, "resolve_install", return_value=access))
            stack.enter_context(patch.object(meta_route, "is_valid_user_id", return_value=True))
            stack.enter_context(patch.object(meta_route, "resolve_external_ids", return_value=(None, None, None, False)))
            stack.enter_context(patch.object(meta_route, "resolve", AsyncMock(return_value=("600", "500"))))
            stack.enter_context(patch.object(meta_route, "fetch_kitsu_meta", AsyncMock(return_value=finished_kitsu)))
            stack.enter_context(patch.object(meta_route, "fetch_provider_overrides", AsyncMock(return_value=(None, None))))

            r1 = await app.test_client().get("/tok/meta/series/kitsu:500.json")
            b1 = await r1.get_json()
            self.assertEqual(b1["meta"]["videos"][0]["title"], "Old Ep")
            self.assertIn("max-age=300", r1.headers.get("Cache-Control", ""))

            # Personalized keeps shorter 60s tier
            user["skip_recap_episodes"] = True
            r_pers = await app.test_client().get("/tok/meta/series/kitsu:500.json")
            self.assertIn("max-age=60", r_pers.headers.get("Cache-Control", ""))
            user["skip_recap_episodes"] = False

            gate.set()
            await asyncio.sleep(0.05)

            # Fresh write keeps 30-day expires_at and bg refresh updated Mongo
            doc = self.db.anizp_meta_cache.find_one({"key": "al_500"})
            self.assertEqual(doc["data"]["episodes"]["1"]["title"]["en"], "New Ep")
            self.assertEqual((doc["expires_at"] - doc["updated_at"]).days, 30)

        # Advance 7 hours -> 404 keeps positive record, error returns positive record
        clock[0] += dt.timedelta(hours=7)
        client.get.side_effect = None
        client.get.return_value = httpx.Response(404)
        with patch.object(fetchers, "get_client", return_value=client):
            res_404 = await fetchers.fetch_anizp_metadata(anilist_id="500")
            await asyncio.sleep(0.05)
        self.assertEqual(res_404["episodes"]["1"]["title"]["en"], "New Ep")
        self.assertEqual(self.db.anizp_meta_cache.find_one({"key": "al_500"})["data"]["episodes"]["1"]["title"]["en"], "New Ep")

        client.get.side_effect = httpx.RequestError("net")
        with patch.object(fetchers, "get_client", return_value=client):
            res_err = await fetchers.fetch_anizp_metadata(anilist_id="500")
            await asyncio.sleep(0.05)
        self.assertEqual(res_err["episodes"]["1"]["title"]["en"], "New Ep")

        # Finished show (>30 days old) stays fresh for 30 days
        self.db.anizp_meta_cache.update_one(
            {"key": "al_700"},
            {
                "$set": {
                    "key": "al_700",
                    "data": {"mappings": {"anilist_id": 700}, "episodes": {"1": {"airdate": "2020-01-01"}}},
                    "updated_at": clock[0] - dt.timedelta(days=20),
                    "expires_at": clock[0] + dt.timedelta(days=10),
                }
            },
            upsert=True,
        )
        client.get.reset_mock()
        with patch.object(fetchers, "get_client", return_value=client):
            await fetchers.fetch_anizp_metadata(anilist_id="700")
        client.get.assert_not_called()

        # Positive fetch after cached miss clears is_miss on main and alias keys
        self.db.anizp_meta_cache.update_many(
            {"key": {"$in": ["al_800", "mal_801"]}},
            {"$set": {"data": {}, "is_miss": True, "expires_at": clock[0] - dt.timedelta(minutes=1)}},
            upsert=True,
        )
        self.db.anizp_meta_cache.update_one({"key": "al_800"}, {"$set": {"is_miss": True, "data": {}, "expires_at": clock[0] - dt.timedelta(minutes=1)}}, upsert=True)
        self.db.anizp_meta_cache.update_one({"key": "mal_801"}, {"$set": {"is_miss": True, "data": {}, "expires_at": clock[0] - dt.timedelta(minutes=1)}}, upsert=True)
        client.get.side_effect = None
        client.get.return_value = httpx.Response(
            200, json={"mappings": {"anilist_id": 800, "mal_id": 801}, "episodes": {"1": {"airdate": "2020-01-01"}}}
        )
        with patch.object(fetchers, "get_client", return_value=client):
            await fetchers.fetch_anizp_metadata(anilist_id="800")
        self.assertNotIn("is_miss", self.db.anizp_meta_cache.find_one({"key": "al_800"}))
        self.assertNotIn("is_miss", self.db.anizp_meta_cache.find_one({"key": "mal_801"}))

        # Expired legacy record with usable data AND is_miss: true followed by 404 or error is kept and returned
        legacy_data = {"mappings": {"anilist_id": 900}, "episodes": {"1": {"airdate": "2020-01-01"}}}
        self.db.anizp_meta_cache.update_one(
            {"key": "al_900"},
            {"$set": {"key": "al_900", "data": legacy_data, "is_miss": True, "expires_at": clock[0] - dt.timedelta(hours=1)}},
            upsert=True,
        )
        client.get.return_value = httpx.Response(404)
        with patch.object(fetchers, "get_client", return_value=client):
            res_leg = await fetchers.fetch_anizp_metadata(anilist_id="900")
        self.assertEqual(res_leg, legacy_data)
        self.assertEqual(self.db.anizp_meta_cache.find_one({"key": "al_900"})["data"], legacy_data)
