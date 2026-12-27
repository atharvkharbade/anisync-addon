import tests  # noqa: F401  isort: skip

import asyncio
import datetime as dt
import json
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import mongomock
from quart import Quart

from app.routes.catalog.discovery import builder as discovery_builder
from app.routes.catalog.discovery import handler as discovery_handler


class TestDiscoveryRefreshAndSchedule(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = mongomock.MongoClient()["anisync_a7_a8"]
        self.app = Quart(__name__)
        discovery_handler._discovery_prefetch_task = None
        discovery_handler._fribb_refresh_task = None
        discovery_handler._discovery_wake_event = None
        discovery_handler._discovery_wake_loop = None
        discovery_handler._discovery_refresh_in_flight = False
        discovery_handler._discovery_last_finished_at = None

    async def asyncTearDown(self):
        for task in (discovery_handler._discovery_prefetch_task, discovery_handler._fribb_refresh_task):
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        discovery_handler._discovery_prefetch_task = None
        discovery_handler._fribb_refresh_task = None
        discovery_handler._discovery_wake_event = None
        discovery_handler._discovery_wake_loop = None
        discovery_handler._discovery_refresh_in_flight = False
        discovery_handler._discovery_last_finished_at = None

    async def test_expired_base_cache_wakes_loop_once_for_burst(self):
        past = datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=1)
        self.db.get_collection("discovery_catalogs_cache").insert_one({
            "catalog_id": "anisync_trending",
            "metas": [{"id": "kitsu:1", "name": "Show 1", "type": "series"}],
            "expires_at": past,
        })
        refresh_started = asyncio.Event()
        release_refresh = asyncio.Event()
        calls = 0

        async def fake_update():
            nonlocal calls
            calls += 1
            if calls == 2:
                refresh_started.set()
                await release_refresh.wait()

        real_sleep = asyncio.sleep
        user = {"uid": "u1", "enable_discovery_catalogs": True}
        with (
            patch.object(discovery_handler, "db", self.db),
            patch.object(discovery_handler, "update_discovery_catalogs_cache", side_effect=fake_update),
            patch.object(discovery_handler.asyncio, "sleep", AsyncMock()),
            patch.object(discovery_handler, "fribb_mappings_loop", AsyncMock()),
            patch.object(discovery_handler, "format_catalog_metas_async", AsyncMock(side_effect=lambda metas, *a, **k: metas)),
            patch("app.routes.catalog.formatting.get_known_nsfw_kitsu_ids", return_value=set()),
        ):
            discovery_handler.trigger_discovery_catalogs_prefetch()
            # Let initial startup run finish and enter the wake wait.
            for _ in range(20):
                if calls == 1 and not discovery_handler._discovery_refresh_in_flight:
                    break
                await real_sleep(0.01)
            self.assertEqual(calls, 1)
            # Simulate cooldown elapsed since the initial startup run finished.
            discovery_handler._discovery_last_finished_at = (
                discovery_handler._monotonic() - discovery_handler._DISCOVERY_WAKE_COOLDOWN_SECONDS
            )

            async with self.app.test_request_context("/u1/catalog/anime/anisync_trending.json"):
                await discovery_handler.handle_discovery_catalog(user, "u1", "anime", "anisync_trending", {})
                await asyncio.wait_for(refresh_started.wait(), timeout=1.0)
                # Burst while rebuild is in flight must not queue another rebuild.
                await discovery_handler.handle_discovery_catalog(user, "u1", "anime", "anisync_trending", {})
                await discovery_handler.handle_discovery_catalog(user, "u1", "anime", "anisync_trending", {})
                release_refresh.set()
                await real_sleep(0.05)

        self.assertEqual(calls, 2)

    async def test_wake_cooldown_ignores_wakes_within_600s_and_allows_after(self):
        now_mono = [1000.0]
        calls = 0

        async def fake_update():
            nonlocal calls
            calls += 1

        real_sleep = asyncio.sleep
        with (
            patch.object(discovery_handler, "update_discovery_catalogs_cache", side_effect=fake_update),
            patch.object(discovery_handler.asyncio, "sleep", AsyncMock()),
            patch.object(discovery_handler, "fribb_mappings_loop", AsyncMock()),
            patch.object(discovery_handler, "_monotonic", side_effect=lambda: now_mono[0]),
        ):
            discovery_handler.trigger_discovery_catalogs_prefetch()
            for _ in range(20):
                if calls == 1 and not discovery_handler._discovery_refresh_in_flight:
                    break
                await real_sleep(0.01)
            self.assertEqual(calls, 1)

            # Two wakes within 600s after a finished rebuild cause no second rebuild.
            now_mono[0] = 1100.0
            discovery_handler.trigger_discovery_catalogs_prefetch(wake=True)
            now_mono[0] = 1599.0
            discovery_handler.trigger_discovery_catalogs_prefetch(wake=True)
            await real_sleep(0.05)
            self.assertEqual(calls, 1)

            # A wake after the 600s cooldown triggers a rebuild.
            now_mono[0] = 1600.0
            discovery_handler.trigger_discovery_catalogs_prefetch(wake=True)
            for _ in range(20):
                if calls == 2:
                    break
                await real_sleep(0.01)
            self.assertEqual(calls, 2)

    async def test_expired_computed_empty_schedule_day_returns_empty_not_base(self):
        past = datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=1)
        self.db.get_collection("discovery_catalogs_cache").insert_one({
            "catalog_id": "anisync_schedule",
            "metas": [{"id": "kitsu:1", "name": "Monday Show", "type": "series", "airing_day": "Monday"}],
            "expires_at": past,
        })
        user = {"uid": "u1", "enable_discovery_catalogs": True}
        with (
            patch.object(discovery_handler, "db", self.db),
            patch.object(discovery_handler, "trigger_discovery_catalogs_prefetch") as trigger,
            patch.object(discovery_handler, "format_catalog_metas_async", AsyncMock(side_effect=lambda metas, *a, **k: metas)),
        ):
            async with self.app.test_request_context("/u1/catalog/anime/anisync_schedule/genre=Sunday.json"):
                resp = await discovery_handler.handle_discovery_catalog(
                    user, "u1", "anime", "anisync_schedule", {"genre": "Sunday"},
                )
        body = await resp.get_json()
        self.assertEqual(body["metas"], [])
        cc = resp.headers.get("Cache-Control", "")
        self.assertIn("max-age=30", cc)
        self.assertNotIn("stale-while-revalidate", cc)
        trigger.assert_called_once_with(wake=True)


class TestColdDiscovery(unittest.IsolatedAsyncioTestCase):
    async def test_cold_cache_returns_empty_and_triggers_background_refresh(self):
        db = mongomock.MongoClient()["anisync_a21"]
        app = Quart(__name__)
        user = {"uid": "u_a21", "enable_discovery_catalogs": True}
        with (
            patch.object(discovery_handler, "db", db),
            patch.object(discovery_handler, "trigger_discovery_catalogs_prefetch") as trigger,
            patch.object(discovery_handler, "update_discovery_catalogs_cache", AsyncMock()) as rebuild,
        ):
            async with app.test_request_context("/u_a21/catalog/anime/anisync_trending.json"):
                resp = await discovery_handler.handle_discovery_catalog(
                    user, "u_a21", "anime", "anisync_trending", {},
                )
        self.assertEqual(await resp.get_json(), {"metas": []})
        self.assertIn("max-age=30", resp.headers.get("Cache-Control", ""))
        trigger.assert_called_once_with(wake=True)
        rebuild.assert_not_awaited()


def _make_media(kitsu_id: str, title: str, **extra):
    return {
        "id": f"kitsu:{kitsu_id}",
        "kitsu_id": kitsu_id,
        "anilist_id": None,
        "mal_id": None,
        "name": title,
        "title_obj": {"english": title, "romaji": title, "native": title},
        "poster": f"https://media.kitsu.app/{kitsu_id}.jpg",
        "type": "series",
        "genres": ["Action"],
        "tags": [],
        **extra,
    }


class TestExpiredSubgenres(unittest.IsolatedAsyncioTestCase):
    async def test_handler_ignores_long_expired_subgenre_and_keeps_recent_expired(self):
        mongo_db = mongomock.MongoClient().test
        now = dt.datetime.now(dt.UTC).replace(tzinfo=None)
        col = mongo_db.get_collection("discovery_catalogs_cache")

        fresh_mon = _make_media("101", "Fresh Monday Show", airing_day="Monday", is_today=False)
        fresh_tue = _make_media("102", "Fresh Tuesday Show", airing_day="Tuesday", is_today=False)
        stale_sep = _make_media("999", "September Leftover", airing_day="Monday", is_today=False)
        next_season_item = _make_media("201", "Recent Next Season Show", season="WINTER")
        current_season_item = _make_media("202", "Base Current Season Show", season="FALL")

        col.insert_many([
            {
                "catalog_id": "anisync_schedule",
                "metas": [fresh_mon, fresh_tue],
                "expires_at": now + dt.timedelta(hours=10),
            },
            {
                "catalog_id": "anisync_schedule:Monday",
                "metas": [stale_sep],
                "expires_at": now - dt.timedelta(days=90),
            },
            {
                "catalog_id": "anisync_seasonal",
                "metas": [current_season_item],
                "expires_at": now + dt.timedelta(hours=10),
            },
            {
                "catalog_id": "anisync_seasonal:Next Season",
                "metas": [next_season_item],
                "expires_at": now - dt.timedelta(hours=1),
            },
        ])

        app = Quart(__name__)
        user = {"enable_discovery_catalogs": True, "hide_nsfw": False, "discover_source": "blend"}

        async def fake_format(metas, *_args, **_kwargs):
            return list(metas)

        with (
            patch.object(discovery_handler, "db", mongo_db),
            patch.object(discovery_handler, "format_catalog_metas_async", side_effect=fake_format),
            patch.object(discovery_handler, "trigger_discovery_catalogs_prefetch") as prefetch_mock,
            patch("app.routes.catalog.sorting.content_filters.movie_release_dates", new=AsyncMock(return_value=({}, False))),
        ):
            async with app.test_request_context("/tok/catalog/series/anisync_schedule/genre=Monday.json"):
                resp = await discovery_handler.handle_discovery_catalog(
                    user, "u1", "series", "anisync_schedule", {"genre": "Monday"}
                )
            mon_payload = json.loads(await resp.get_data(as_text=True))
            self.assertEqual([m["name"] for m in mon_payload["metas"]], ["Fresh Monday Show"])

            async with app.test_request_context("/tok/catalog/series/anisync_seasonal/genre=Next%20Season.json"):
                resp2 = await discovery_handler.handle_discovery_catalog(
                    user, "u1", "series", "anisync_seasonal", {"genre": "Next Season"}
                )
            next_payload = json.loads(await resp2.get_data(as_text=True))
            self.assertEqual([m["name"] for m in next_payload["metas"]], ["Recent Next Season Show"])
            prefetch_mock.assert_called_with(wake=True)

    async def test_builder_cleanup_only_deletes_long_expired_leftover_blend_docs(self):
        mongo_db = mongomock.MongoClient().test
        now = dt.datetime.now(dt.UTC).replace(tzinfo=None)
        col = mongo_db.get_collection("discovery_catalogs_cache")

        col.insert_many([
            {
                "catalog_id": "anisync_schedule:Monday",
                "metas": [{"id": "old"}],
                "expires_at": now - dt.timedelta(days=90),
            },
            {
                "catalog_id": "anisync_seasonal:Next Season",
                "metas": [{"id": "old_active_key"}],
                "expires_at": now - dt.timedelta(days=90),
            },
            {
                "catalog_id": "anisync_recent_leftover",
                "metas": [{"id": "recent"}],
                "expires_at": now - dt.timedelta(hours=1),
            },
            {
                "catalog_id": "anisync_old_anilist_doc",
                "source": "anilist",
                "metas": [{"id": "al"}],
                "expires_at": now - dt.timedelta(days=90),
            },
        ])

        empty_supp = {
            k: []
            for k in (
                "jikan_pop", "jikan_airing", "jikan_top", "jikan_movies", "jikan_season_now",
                "jikan_schedule", "jikan_fav", "kitsu_pop", "kitsu_rating", "kitsu_airing",
                "kitsu_season", "kitsu_movie",
            )
        }
        with (
            patch.object(discovery_builder, "db", mongo_db),
            patch.object(discovery_builder.anilist_api, "_gql", new=AsyncMock(return_value={"data": {}})),
            patch.object(discovery_builder, "fetch_supplemental_discovery_data", new=AsyncMock(return_value=empty_supp)),
            patch.object(discovery_builder, "bulk_resolve_to_kitsu", new=AsyncMock(return_value={})),
            patch("app.services.kitsu_art.fill_missing_posters", new=AsyncMock()),
            patch("app.api.mal.get_anime_ranking", new=AsyncMock(return_value=[])),
            patch("app.api.mal.get_seasonal_anime", new=AsyncMock(return_value=[])),
            patch("app.lib.meta_providers.bg_warm_anizip", new=AsyncMock()),
        ):
            await discovery_builder.update_discovery_catalogs_cache()

        remaining = list(col.find({}, {"catalog_id": 1, "source": 1, "_id": 0}))
        remaining_ids = {(d["catalog_id"], d.get("source")) for d in remaining}
        self.assertNotIn(("anisync_schedule:Monday", None), remaining_ids)
        self.assertIn(("anisync_seasonal:Next Season", None), remaining_ids)
        self.assertIn(("anisync_recent_leftover", None), remaining_ids)
        self.assertIn(("anisync_old_anilist_doc", "anilist"), remaining_ids)
