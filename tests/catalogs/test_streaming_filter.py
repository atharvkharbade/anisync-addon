import tests  # noqa: F401  isort: skip

import asyncio
import json
import unittest
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import mongomock
from werkzeug.datastructures import MultiDict

from app.factory import create_app
from app.routes.catalog import custom as custom_catalog
from app.routes.catalog.custom import handle_custom_catalog
from app.routes.catalog.discovery.handler import handle_discovery_catalog
from app.routes.catalog.recommendations import handle_recommendations_catalog
from app.routes.catalog.sorting import apply_content_filters
from app.routes.ui.config_form import handle_configure_form
from app.services import tmdb, tmdb_streaming
from config import Config


def movie(number, **meta):
    return {"id": f"kitsu:{number}", "name": f"Movie {number}", "type": "movie", **meta}


class TestTMDBContentFilter(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().test
        self.enterContext(patch.object(tmdb, "db", self.db))
        self.enterContext(patch.object(tmdb, "_inflight", {}))
        self.enterContext(patch.object(tmdb.Config, "TMDB_API_KEY", "fixture-key"))
        self.enterContext(patch.object(tmdb.Config, "TMDB_READ_TOKEN", ""))
        self.user = {"hide_unreleased_movies_catalogs": True, "content_region": "IN"}

    async def test_date_priority(self):
        dates = {
            "IN": {"4": ["2026-07-01", "2026-06-01"]},
            "US": {"4": ["2026-05-01"]},
            "CA": {"4": ["2026-03-01"], "5": ["2026-02-05"]},
            "JP": {"6": ["2026-02-01"], "3": ["2026-01-04"], "1": ["2026-01-01"]},
        }
        expected = (
            ("2026-06-01", "IN", "4"), ("2026-05-01", "US", "4"), ("2026-03-01", "CA", "4"),
            ("2026-02-01", "JP", "6"), ("2026-02-05", "CA", "5"),
        )
        for value, country, kind in expected:
            self.assertEqual(tmdb.home_release_date(dates, "IN").date().isoformat(), value)
            del dates[country][kind]
        self.assertEqual(tmdb.home_release_date(dates, "IN"), datetime(2026, 1, 1, tzinfo=UTC) + timedelta(days=180))

    async def test_fallback_for_missing_and_empty_docs_and_ignore_generic_ids(self):
        self.db.fribb_mappings.insert_many([
            {"kitsu_id": 2, "tmdb_id": "207"},
            {"kitsu_id": 3, "tmdb_movie_id": "301"},
            {"kitsu_id": 4, "tmdb_movie_id": "401"},
        ])
        self.db.tmdb_release_cache.insert_one({
            "tmdb_movie_id": "401", "dates": {}, "expires_at": datetime.now(UTC) + timedelta(days=1),
        })
        entries = [
            movie(1), movie(2, status="upcoming"), movie(3, status="current"), movie(4, start_date="2999-01-01"),
        ]
        pending = {}
        with patch.object(tmdb, "_fetch_release_dates", new_callable=AsyncMock) as fetch:
            filtered = await apply_content_filters(entries, self.user, "row", context="catalog", pending=pending)
            await asyncio.gather(*tmdb._inflight.values())
        self.assertEqual(filtered, [entries[0], entries[2]])
        self.assertEqual(pending, {"tmdb": True})
        fetch.assert_awaited_once_with("301")

    async def test_expired_doc_keeps_deciding_while_refreshing(self):
        self.db.fribb_mappings.insert_one({"kitsu_id": 1, "tmdb_movie_id": "100"})
        self.db.tmdb_release_cache.insert_one({
            "tmdb_movie_id": "100", "dates": {"IN": {"4": ["2999-01-01"]}},
            "expires_at": datetime.now(UTC) - timedelta(days=1),
        })
        pending = {}
        with patch.object(tmdb, "_fetch_release_dates", new_callable=AsyncMock) as fetch:
            filtered = await apply_content_filters(
                [movie(1, status="finished")], self.user, "row", context="catalog", pending=pending,
            )
            await asyncio.gather(*tmdb._inflight.values())
        self.assertEqual(filtered, [])
        self.assertFalse(pending)
        fetch.assert_awaited_once_with("100")

    async def test_background_fetch_cap_dedupe_and_no_credentials(self):
        self.db.fribb_mappings.insert_many([{"kitsu_id": i, "tmdb_movie_id": str(i)} for i in range(1, 26)])
        movies = [movie(i) for i in range(1, 26)]
        release = asyncio.Event()

        async def wait(_):
            await release.wait()

        with patch.object(tmdb, "_fetch_release_dates", side_effect=wait) as fetch:
            self.assertEqual(await tmdb.movie_release_dates(movies, "US"), ({}, True))
            self.assertEqual(len(tmdb._inflight), 20)
            await tmdb.movie_release_dates(movies[:20], "US")
            self.assertEqual(len(tmdb._inflight), 20)
            release.set()
            await asyncio.gather(*tmdb._inflight.values())
            self.assertEqual(fetch.await_count, 20)
            with patch.object(tmdb.Config, "TMDB_API_KEY", ""), patch.object(tmdb, "_read_movie_cache") as read:
                self.assertEqual(await tmdb.movie_release_dates(movies, "US"), ({}, False))
                read.assert_not_called()
                self.assertEqual(fetch.await_count, 20)

    async def test_tmdb_client_cache_expiry_and_auth(self):
        for movie_id, status, kind, days in (("1", 200, 4, 14), ("2", 200, 3, 2), ("3", 404, 4, 7)):
            payload = {"results": [{"iso_3166_1": "IN", "release_dates": [
                {"type": kind, "release_date": "2021-01-01T00:00:00.000Z"},
            ]}]}
            client = Mock(get=AsyncMock(return_value=Mock(status_code=status, json=Mock(return_value=payload))))
            with patch.object(tmdb, "get_client", return_value=client), patch.object(
                tmdb.Config, "TMDB_READ_TOKEN", "fixture-token" if movie_id == "1" else "",
            ):
                await tmdb._fetch_release_dates(movie_id)
            doc = self.db.tmdb_release_cache.find_one({"tmdb_movie_id": movie_id})
            self.assertEqual(doc["expires_at"] - doc["fetched_at"], timedelta(days=days))
            self.assertEqual(bool(doc["dates"]), status == 200)
            kwargs = client.get.call_args.kwargs
            self.assertEqual(kwargs["params"], None if movie_id == "1" else {"api_key": "fixture-key"})
            self.assertEqual(kwargs["headers"], {"Authorization": "Bearer fixture-token"} if movie_id == "1" else {})

    async def test_cold_cache_headers_for_discover_custom_and_recommendations(self):
        app = create_app()
        row = [movie(1)]
        self.db.fribb_mappings.insert_one({"kitsu_id": 1, "tmdb_movie_id": "1"})
        self.db.discovery_catalogs_cache.insert_one({"catalog_id": "anisync_trending", "metas": row})
        user = {
            **self.user, "hide_nsfw": False, "enable_recommendations": True, "enable_discovery_catalogs": True,
            "custom_catalogs": [{"id": "custom_row", "kind": "anilist_search", "params": {}}],
        }
        with (
            patch("app.routes.catalog.discovery.handler.db", self.db),
            patch("app.routes.catalog.discovery.handler.format_catalog_metas_async", side_effect=lambda items, *_: items),
            patch("app.routes.catalog.custom.format_catalog_metas_async", side_effect=lambda items, *_: items),
            patch("app.routes.catalog.custom.fetch_custom_catalog_items", return_value=(row, 1, 1)),
            patch("app.routes.catalog.recommendations.format_catalog_metas_async", side_effect=lambda items, *_: items),
            patch("app.routes.catalog.recommendations.trigger_recommendation_update_background"),
            patch("app.routes.catalog.recommendations.get_cached_recommendations", return_value={"rec_items": row}),
            patch.object(tmdb, "_fetch_release_dates", new_callable=AsyncMock),
        ):
            async with app.test_request_context("/"):
                for handler, name, normal in (
                    (handle_discovery_catalog, "anisync_trending", "public, max-age=3600, stale-while-revalidate=7200"),
                    (handle_custom_catalog, "custom_row", "public, max-age=300, stale-while-revalidate=600"),
                    (handle_recommendations_catalog, "anisync_rec", "public, max-age=3600, stale-while-revalidate=7200"),
                ):
                    with self.subTest(name=name):
                        cold = await handler(user, "u", "anime", name, {})
                        self.assertEqual(cold.headers["Cache-Control"], "public, max-age=300, stale-while-revalidate=600")
                        await asyncio.gather(*tmdb._inflight.values())
                        self.db.tmdb_release_cache.insert_one({
                            "tmdb_movie_id": "1", "dates": {}, "expires_at": datetime.now(UTC) + timedelta(days=1),
                        })
                        known = await handler(user, "u", "anime", name, {})
                        self.assertEqual(known.headers["Cache-Control"], normal)
                        self.db.tmdb_release_cache.delete_many({})

    async def test_save_content_region(self):
        users = self.db.users
        user = {"uid": "fixture", "manifest_token": "fixture-token", "allow_legacy_uid": False, "is_guest": True}
        users.insert_one(dict(user))
        with patch("app.routes.ui.config_form.users_collection", users), patch("app.routes.ui.config_form.invalidate_user_watchlist_cache"):
            for submitted, expected in ((" in ", "IN"), ("XX", "US")):
                await handle_configure_form(user, MultiDict({"content_region": submitted}))
                self.assertEqual(users.find_one()["content_region"], expected)


class TmdbBothAndAvailabilityFilterTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.client = mongomock.MongoClient()
        self.db = self.client["anisync_test"]
        tmdb_streaming._availability_inflight.clear()

    def tearDown(self):
        for task in list(tmdb_streaming._availability_inflight.values()):
            task.cancel()
        tmdb_streaming._availability_inflight.clear()
        self.client.close()

    async def test_both_providers_merged_and_sorted_by_best_priority(self):
        future = datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=12)
        self.db.tmdb_providers_cache.insert_many(
            [
                {
                    "media": "series",
                    "region": "IN",
                    "expires_at": future,
                    "providers": [
                        {"provider_id": 8, "provider_name": "Netflix", "display_priority": 5, "logo_path": ""},
                        {"provider_id": 283, "provider_name": "Crunchyroll", "display_priority": 10, "logo_path": ""},
                    ],
                },
                {
                    "media": "movie",
                    "region": "IN",
                    "expires_at": future,
                    "providers": [
                        {"provider_id": 8, "provider_name": "Netflix", "display_priority": 2, "logo_path": ""},
                        {"provider_id": 2336, "provider_name": "JioHotstar", "display_priority": 6, "logo_path": ""},
                    ],
                },
            ]
        )
        with (
            patch.object(tmdb_streaming, "db", self.db),
            patch.object(tmdb_streaming, "has_tmdb_credentials", return_value=True),
        ):
            merged = await tmdb_streaming.get_tmdb_watch_providers("both", "IN")
        self.assertEqual([p["provider_id"] for p in merged], [8, 2336, 283])
        self.assertEqual(merged[0]["display_priority"], 2)

    async def test_both_titles_interleaved_deduped_and_capped_after_mapping(self):
        future = datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=12)
        self.db.tmdb_providers_cache.insert_many(
            [
                {"media": "series", "region": "US", "expires_at": future, "providers": [{"provider_id": 8, "provider_name": "Netflix", "display_priority": 1}]},
                {"media": "movie", "region": "US", "expires_at": future, "providers": [{"provider_id": 8, "provider_name": "Netflix", "display_priority": 1}]},
            ]
        )
        # 60 series (first 10 unmapped) + 60 movies (1 dup kitsu_id with series) -> cap 100 after mapping/dedup
        series_items = [
            {"id": 1000 + i, "tmdb_id": 1000 + i, "mediatype": "tv", "title": f"Series {i}", "poster": "", "year": 2024, "adult": False}
            for i in range(60)
        ]
        movie_items = [
            {"id": 2000 + i, "tmdb_id": 2000 + i, "mediatype": "movie", "title": f"Movie {i}", "poster": "", "year": 2024, "adult": False}
            for i in range(60)
        ]
        self.db.tmdb_discover_cache.insert_many(
            [
                {"provider_id": 8, "media": "series", "region": "US", "expires_at": future, "items": series_items},
                {"provider_id": 8, "media": "movie", "region": "US", "expires_at": future, "items": movie_items},
            ]
        )

        def fake_fribb(items):
            mapped = []
            for item in items:
                tid = item["tmdb_id"]
                if item["mediatype"] == "tv" and tid >= 1050:
                    continue  # unmapped
                kid = "5000" if tid in (1000, 2000) else str(tid)
                mapped.append({"id": f"kitsu:{kid}", "kitsu_id": kid, "name": item["title"], "type": "series" if item["mediatype"] == "tv" else "movie"})
            return mapped, len(mapped), len(items)

        async def fake_enrich(items):
            return items, False, False

        with (
            patch.object(tmdb_streaming, "db", self.db),
            patch.object(tmdb_streaming, "has_tmdb_credentials", return_value=True),
            patch.object(custom_catalog, "has_tmdb_credentials", return_value=True),
            patch.object(custom_catalog, "map_mdblist_items_via_fribb", side_effect=fake_fribb),
            patch.object(custom_catalog, "enrich_tmdb_metas_with_anilist", side_effect=fake_enrich),
        ):
            enriched, count, total = await custom_catalog._fetch_tmdb_streaming_items(
                {"provider_id": 8, "media": "both"}, content_region="US"
            )

        self.assertEqual(total, 120)
        self.assertEqual(count, 100)
        self.assertEqual(len(enriched), 100)
        # All kitsu_ids unique
        kids = [m["kitsu_id"] for m in enriched]
        self.assertEqual(len(kids), len(set(kids)))
        # Both series and movies are interleaved in the top items
        types_top_10 = {m["type"] for m in enriched[:10]}
        self.assertEqual(types_top_10, {"series", "movie"})

    async def test_availability_cache_hides_confirmed_empty_and_keeps_new_providers(self):
        future = datetime.now(UTC).replace(tzinfo=None) + timedelta(days=20)
        self.db.tmdb_providers_cache.insert_one(
            {
                "media": "series",
                "region": "IN",
                "expires_at": future,
                "providers": [
                    {"provider_id": 8, "provider_name": "Netflix", "display_priority": 1},
                    {"provider_id": 999, "provider_name": "EmptyApp", "display_priority": 2},
                    {"provider_id": 777, "provider_name": "BrandNewApp", "display_priority": 3},
                ],
            }
        )
        self.db.tmdb_provider_availability_cache.insert_one(
            {
                "media": "series",
                "region": "IN",
                "empty_provider_ids": [999],
                "expires_at": future,
            }
        )
        with (
            patch.object(tmdb_streaming, "db", self.db),
            patch.object(tmdb_streaming, "has_tmdb_credentials", return_value=True),
            patch.object(tmdb_streaming, "_tmdb_get_json", new=AsyncMock()) as tmdb_get,
        ):
            visible = await tmdb_streaming.get_nonempty_tmdb_watch_providers("series", "IN")

        self.assertEqual([p["provider_id"] for p in visible], [8, 777])
        tmdb_get.assert_not_awaited()

    async def test_both_hides_provider_only_when_empty_in_series_and_movies(self):
        future = datetime.now(UTC).replace(tzinfo=None) + timedelta(days=20)
        provs = [
            {"provider_id": 8, "provider_name": "Netflix", "display_priority": 1},
            {"provider_id": 50, "provider_name": "MoviesOnly", "display_priority": 2},
            {"provider_id": 99, "provider_name": "AlwaysEmpty", "display_priority": 3},
        ]
        self.db.tmdb_providers_cache.insert_many(
            [
                {"media": "series", "region": "US", "expires_at": future, "providers": provs},
                {"media": "movie", "region": "US", "expires_at": future, "providers": provs},
            ]
        )
        self.db.tmdb_provider_availability_cache.insert_many(
            [
                {"media": "series", "region": "US", "empty_provider_ids": [50, 99], "expires_at": future},
                {"media": "movie", "region": "US", "empty_provider_ids": [99], "expires_at": future},
            ]
        )
        with (
            patch.object(tmdb_streaming, "db", self.db),
            patch.object(tmdb_streaming, "has_tmdb_credentials", return_value=True),
        ):
            visible = await tmdb_streaming.get_nonempty_tmdb_watch_providers("both", "US")
        self.assertEqual([p["provider_id"] for p in visible], [8, 50])

    async def test_probe_errors_fail_open_and_skip_30d_cache_when_widespread(self):
        future = datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=12)
        self.db.tmdb_providers_cache.insert_one(
            {
                "media": "series",
                "region": "JP",
                "expires_at": future,
                "providers": [
                    {"provider_id": 1, "provider_name": "OkShow", "display_priority": 1},
                    {"provider_id": 2, "provider_name": "ErrOne", "display_priority": 2},
                    {"provider_id": 3, "provider_name": "ErrTwo", "display_priority": 3},
                ],
            }
        )

        async def flaky_tmdb(path, params):
            pid = params.get("with_watch_providers")
            if pid == "1":
                return {"total_results": 5, "results": [{"id": 10}]}
            raise RuntimeError("TMDB 503")

        with (
            patch.object(tmdb_streaming, "db", self.db),
            patch.object(tmdb_streaming, "has_tmdb_credentials", return_value=True),
            patch.object(tmdb_streaming, "_tmdb_get_json", side_effect=flaky_tmdb),
        ):
            visible = await tmdb_streaming.get_nonempty_tmdb_watch_providers("series", "JP")

        # Errored providers stay visible
        self.assertEqual([p["provider_id"] for p in visible], [1, 2, 3])
        # >20% errored -> do NOT persist 30-day cache
        self.assertIsNone(self.db.tmdb_provider_availability_cache.find_one({"media": "series", "region": "JP"}))

    async def test_cold_timeout_returns_full_list_without_cancelling_background_scan(self):
        future = datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=12)
        self.db.tmdb_providers_cache.insert_one(
            {
                "media": "series",
                "region": "GB",
                "expires_at": future,
                "providers": [
                    {"provider_id": 8, "provider_name": "Netflix", "display_priority": 1},
                    {"provider_id": 404, "provider_name": "EmptyGB", "display_priority": 2},
                ],
            }
        )
        gate = asyncio.Event()

        async def slow_tmdb(path, params):
            await gate.wait()
            if params.get("with_watch_providers") == "404":
                return {"total_results": 0, "results": []}
            return {"total_results": 10, "results": [{"id": 1}]}

        with (
            patch.object(tmdb_streaming, "db", self.db),
            patch.object(tmdb_streaming, "has_tmdb_credentials", return_value=True),
            patch.object(tmdb_streaming, "_tmdb_get_json", side_effect=slow_tmdb),
        ):
            first = await tmdb_streaming.get_nonempty_tmdb_watch_providers("series", "GB", wait_seconds=0.05)
            # Timed out -> returns full list immediately
            self.assertEqual([p["provider_id"] for p in first], [8, 404])
            # Background task is still running, not cancelled
            task = tmdb_streaming._availability_inflight.get(("series", "GB"))
            self.assertIsNotNone(task)
            self.assertFalse(task.cancelled())

            gate.set()
            await task
            # Now cached for 30 days -> second call excludes 404
            second = await tmdb_streaming.get_nonempty_tmdb_watch_providers("series", "GB")
            self.assertEqual([p["provider_id"] for p in second], [8])

    async def test_malformed_tmdb_response_does_not_hide_provider(self):
        future = datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=12)
        self.db.tmdb_providers_cache.insert_one(
            {
                "media": "series",
                "region": "CA",
                "expires_at": future,
                "providers": [
                    {"provider_id": 8, "provider_name": "Netflix", "display_priority": 1},
                ],
            }
        )

        async def malformed_tmdb(path, params):
            return {"total_results": 0}  # missing "results" list

        with (
            patch.object(tmdb_streaming, "db", self.db),
            patch.object(tmdb_streaming, "has_tmdb_credentials", return_value=True),
            patch.object(tmdb_streaming, "_tmdb_get_json", side_effect=malformed_tmdb),
        ):
            visible = await tmdb_streaming.get_nonempty_tmdb_watch_providers("series", "CA")

        self.assertEqual([p["provider_id"] for p in visible], [8])
        self.assertIsNone(self.db.tmdb_provider_availability_cache.find_one({"media": "series", "region": "CA"}))

    async def test_single_provider_error_does_not_cache(self):
        future = datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=12)
        self.db.tmdb_providers_cache.insert_one(
            {
                "media": "series",
                "region": "AU",
                "expires_at": future,
                "providers": [
                    {"provider_id": 8, "provider_name": "Netflix", "display_priority": 1},
                ],
            }
        )

        with (
            patch.object(tmdb_streaming, "db", self.db),
            patch.object(tmdb_streaming, "has_tmdb_credentials", return_value=True),
            patch.object(tmdb_streaming, "_tmdb_get_json", side_effect=RuntimeError("timeout")),
        ):
            visible = await tmdb_streaming.get_nonempty_tmdb_watch_providers("series", "AU")

        self.assertEqual([p["provider_id"] for p in visible], [8])
        self.assertIsNone(self.db.tmdb_provider_availability_cache.find_one({"media": "series", "region": "AU"}))

    async def test_cross_worker_lease_prevents_duplicate_scan(self):
        future = datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=12)
        self.db.tmdb_providers_cache.insert_one(
            {
                "media": "series",
                "region": "DE",
                "expires_at": future,
                "providers": [
                    {"provider_id": 8, "provider_name": "Netflix", "display_priority": 1},
                ],
            }
        )
        # Another worker already holds the scan lease
        tmdb_streaming.claim_write_lease("tmdb-avail:series:DE", duration=60, database=self.db)

        with (
            patch.object(tmdb_streaming, "db", self.db),
            patch.object(tmdb_streaming, "has_tmdb_credentials", return_value=True),
            patch.object(tmdb_streaming, "_tmdb_get_json", new=AsyncMock()) as tmdb_get,
        ):
            visible = await tmdb_streaming.get_nonempty_tmdb_watch_providers("series", "DE")

        self.assertEqual([p["provider_id"] for p in visible], [8])
        tmdb_get.assert_not_awaited()


def _tmdb_response(data: dict) -> Mock:
    resp = Mock()
    resp.status_code = 200
    resp.raise_for_status = Mock()
    resp.json = Mock(return_value=data)
    return resp


class TestTmdbStreaming(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.app = create_app()
        self.db = mongomock.MongoClient().db
        self._old_key = Config.TMDB_API_KEY
        self._old_token = Config.TMDB_READ_TOKEN
        Config.TMDB_API_KEY = "test-tmdb-key"
        Config.TMDB_READ_TOKEN = ""

    def tearDown(self):
        Config.TMDB_API_KEY = self._old_key
        Config.TMDB_READ_TOKEN = self._old_token

    async def test_providers_route_auth_ordering_and_24h_cache(self):
        with (
            patch.object(tmdb_streaming, "db", self.db),
            patch("app.routes.catalog.custom.db", self.db),
        ):
            tc = self.app.test_client()

            # Requires signed-in owning user
            unauth = await tc.get("/custom-catalog/tmdb-providers?media=series&region=US")
            self.assertEqual(unauth.status_code, 401)
            self.assertEqual(unauth.headers["Cache-Control"], "no-store")

            fake_client = Mock()
            calls = []

            async def _fake_get(url, headers=None, params=None, timeout=10):
                calls.append((url, params))
                region = params["watch_region"]
                if region == "US":
                    return _tmdb_response(
                        {
                            "results": [
                                {"provider_id": 8, "provider_name": "Netflix", "display_priorities": {"US": 2}},
                                {"provider_id": 283, "provider_name": "Crunchyroll", "display_priorities": {"US": 1}},
                            ]
                        }
                    )
                return _tmdb_response(
                    {
                        "results": [
                            {"provider_id": 84, "provider_name": "U-NEXT", "display_priorities": {"JP": 1}},
                        ]
                    }
                )

            fake_client.get = AsyncMock(side_effect=_fake_get)
            user = {"uid": "user_8", "content_region": "US"}

            with (
                patch.object(tmdb_streaming, "get_client", return_value=fake_client),
                patch("app.routes.auth.access.owning_user", return_value=user),
            ):
                bad_media = await tc.get("/custom-catalog/tmdb-providers?media=invalid&region=US")
                self.assertEqual(bad_media.status_code, 400)
                self.assertEqual(bad_media.headers["Cache-Control"], "no-store")

                r1 = await tc.get("/custom-catalog/tmdb-providers?media=series&region=US")
                self.assertEqual(r1.status_code, 200)
                self.assertEqual(r1.headers["Cache-Control"], "no-store")
                data1 = await r1.get_json()
                self.assertEqual([p["provider_id"] for p in data1["providers"]], [283, 8])

                # Warm cache hits without calling TMDB again (neither providers nor availability scan)
                calls_after_r1 = len(calls)
                r2 = await tc.get("/custom-catalog/tmdb-providers?media=series&region=US")
                self.assertEqual(r2.status_code, 200)
                self.assertEqual(len(calls), calls_after_r1)
                provider_calls = [c for c in calls if "/watch/providers/" in c[0]]
                self.assertEqual(len(provider_calls), 1)

                # Movie + region uses watch_region too and separate cache key
                r3 = await tc.get("/custom-catalog/tmdb-providers?media=movie&region=JP")
                self.assertEqual(r3.status_code, 200)
                movie_provider_calls = [c for c in calls if "/watch/providers/movie" in c[0]]
                self.assertEqual(len(movie_provider_calls), 1)
                self.assertEqual(movie_provider_calls[0][1]["watch_region"], "JP")
                self.assertEqual(data_ids := [p["provider_id"] for p in (await r3.get_json())["providers"]], [84])
                self.assertTrue(data_ids)

    async def test_validation_draft_region_save_and_unavailable_saved_catalog(self):
        user_doc = {
            "uid": "user_8",
            "manifest_token": "tok_stream",
            "content_region": "US",
            "mal_enabled": False,
            "anilist_enabled": False,
            "simkl_enabled": False,
            "kitsu_enabled": False,
            "custom_catalogs": [],
            "last_profile_sync": datetime.now(UTC).replace(tzinfo=None),
        }
        self.db.users.insert_one(dict(user_doc))
        # Seed provider cache: Netflix (8) in US, Hulu-JP (84) only in JP
        future = datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=12)
        self.db.tmdb_providers_cache.insert_many(
            [
                {"media": "series", "region": "US", "expires_at": future, "providers": [{"provider_id": 8, "provider_name": "Netflix"}]},
                {"media": "series", "region": "JP", "expires_at": future, "providers": [{"provider_id": 84, "provider_name": "U-NEXT"}]},
            ]
        )
        self.db.tmdb_discover_cache.insert_many(
            [
                {
                    "provider_id": 84,
                    "media": "series",
                    "region": "JP",
                    "expires_at": future,
                    "items": [{"id": 9001, "tmdb_id": 9001, "mediatype": "tv", "title": "JP Show", "poster": "https://image.tmdb.org/t/p/w500/p.jpg", "year": 2024, "adult": False}],
                },
                {
                    "provider_id": 8,
                    "media": "series",
                    "region": "US",
                    "expires_at": future,
                    "items": [],
                },
            ]
        )
        self.db.fribb_mappings.insert_one({"tmdb_tv_id": "9001", "kitsu_id": "77", "anilist_id": "880"})
        self.db.tmdb_anilist_enrichment_cache.insert_one(
            {
                "key": "al:880",
                "found": True,
                "data": {"id": 880, "genres": ["Action"], "tags": [], "description": "desc", "start_date": "2024-01-01", "isAdult": False},
                "expires_at": future,
                "purge_at": future + timedelta(days=6),
            }
        )

        # Shape validation rejects bad media and unknown provider
        with self.assertRaises(ValueError) as bad_media:
            custom_catalog.canonicalize_custom_params("tmdb_streaming", {"provider_id": 8, "media": "ova"})
        self.assertIn("series, movie, or both", str(bad_media.exception))
        with self.assertRaises(ValueError) as bad_pid:
            custom_catalog.canonicalize_custom_params("tmdb_streaming", {"provider_id": 0, "media": "series"})
        self.assertEqual(str(bad_pid.exception), "Choose a streaming service available in your region.")

        with (
            patch.object(tmdb_streaming, "db", self.db),
            patch("app.routes.catalog.custom.db", self.db),
            patch("app.services.db.users.users_collection", self.db.users),
            patch("app.routes.auth.access.owning_user", return_value=user_doc),
            patch("app.routes.auth.access.owns_account", return_value=True),
            patch("app.routes.ui.routes.owns_account", return_value=True),
            patch("app.routes.ui.routes.grants", return_value=Mock(find_one=Mock(return_value=None))),
            patch("app.routes.ui.config_form.users_collection", self.db.users),
            patch("app.routes.ui.config_form.invalidate_user_watchlist_cache"),
            patch("app.services.stremio_catalog_push.request_push"),
        ):
            tc = self.app.test_client()

            # Previewing JP-only provider while region=US fails with exact message
            bad_prev = await tc.post(
                "/custom-catalog/preview",
                json={"kind": "tmdb_streaming", "params": {"provider_id": 84, "media": "series"}, "content_region": "US"},
            )
            self.assertEqual(bad_prev.status_code, 400)
            self.assertEqual((await bad_prev.get_json())["error"], "Choose a streaming service available in your region.")

            # Switching draft region to JP lets preview succeed
            good_prev = await tc.post(
                "/custom-catalog/preview",
                json={"kind": "tmdb_streaming", "params": {"provider_id": 84, "media": "series"}, "content_region": "JP"},
            )
            self.assertEqual(good_prev.status_code, 200)
            self.assertEqual((await good_prev.get_json())["count"], 1)

            # Saving content_region=JP + JP-only catalog together succeeds against NEW region
            payload_entries = [
                {"id": "pending_1", "kind": "tmdb_streaming", "name": "Anime on U-NEXT", "params": {"provider_id": 84, "media": "series"}},
            ]
            with patch("app.routes.ui.routes.session", {"user": {"uid": "user_8"}}):
                save_ok = await tc.post(
                    "/tok_stream/configure",
                    form={"user_id": "user_8", "content_region": "JP", "custom_catalogs_json": json.dumps(payload_entries)},
                    headers={"Accept": "application/json"},
                )
            self.assertEqual(save_ok.status_code, 200)
            saved_user = self.db.users.find_one({"uid": "user_8"})
            saved_id = saved_user["custom_catalogs"][0]["id"]
            self.assertEqual(saved_user["content_region"], "JP")

            # Changing region back to US without editing saved catalog succeeds and loads empty list
            with patch("app.routes.ui.routes.session", {"user": {"uid": "user_8"}}):
                save_us = await tc.post(
                    "/tok_stream/configure",
                    form={"user_id": "user_8", "content_region": "US"},
                    headers={"Accept": "application/json"},
                )
            self.assertEqual(save_us.status_code, 200)
            live_us = await tc.get(f"/tok_stream/catalog/anime/{saved_id}.json")
            self.assertEqual(live_us.status_code, 200)
            self.assertEqual((await live_us.get_json())["metas"], [])

            # Check Modal UI visibility with and without TMDB key
            with patch("app.routes.ui.routes.session", {"user": {"uid": "user_8"}}):
                page_with_key = await tc.get("/tok_stream/configure")
                self.assertIn("Streaming service", await page_with_key.get_data(as_text=True))
                Config.TMDB_API_KEY = ""
                page_no_key = await tc.get("/tok_stream/configure")
                self.assertNotIn('data-cc-kind="tmdb_streaming"', await page_no_key.get_data(as_text=True))

    async def test_discover_params_max_pages_mapping_and_no_key(self):
        fake_client = Mock()
        calls = []

        async def _discover_get(url, headers=None, params=None, timeout=10):
            calls.append((url, dict(params)))
            page = params["page"]
            if "/discover/tv" in url:
                return _tmdb_response(
                    {
                        "total_pages": 10,
                        "results": [
                            {
                                "id": 100 + page,
                                "name": f"Series P{page}",
                                "poster_path": f"/s{page}.jpg",
                                "first_air_date": "2023-04-01",
                                "adult": page == 1,
                            }
                        ],
                    }
                )
            return _tmdb_response(
                {
                    "total_pages": 1,
                    "results": [
                        {"id": 501, "title": "Shared TV Season Map", "poster_path": "/m.jpg", "release_date": "2022-01-01", "adult": False},
                        {"id": 502, "title": "MAL Only Drops", "poster_path": "/d1.jpg", "release_date": "2022-01-01", "adult": False},
                        {"id": 503, "title": "Unmapped Drops", "poster_path": "/d2.jpg", "release_date": "2022-01-01", "adult": False},
                    ],
                }
            )

        fake_client.get = AsyncMock(side_effect=_discover_get)

        with (
            patch.object(tmdb_streaming, "db", self.db),
            patch.object(tmdb_streaming, "get_client", return_value=fake_client),
        ):
            # No key -> empty list and zero HTTP requests
            Config.TMDB_API_KEY = ""
            self.assertEqual(await tmdb_streaming.discover_tmdb_streaming_titles(8, "series", "US"), [])
            self.assertEqual(len(calls), 0)

            Config.TMDB_API_KEY = "test-tmdb-key"
            tv_items = await tmdb_streaming.discover_tmdb_streaming_titles(8, "series", "US")
            self.assertEqual(len(calls), 5)  # Capped at 5 pages even though total_pages=10
            self.assertEqual(calls[0][0], "https://api.tmdb.org/3/discover/tv")
            self.assertEqual(
                calls[0][1],
                {
                    "with_watch_providers": "8",
                    "watch_region": "US",
                    "with_watch_monetization_types": "flatrate|free|ads",
                    "with_genres": "16",
                    "sort_by": "popularity.desc",
                    "with_origin_country": "JP",
                    "page": 1,
                    "api_key": "test-tmdb-key",
                },
            )
            self.assertEqual(tv_items[0]["poster"], "https://image.tmdb.org/t/p/w500/s1.jpg")
            self.assertTrue(tv_items[0]["adult"])

            # Shared cache hit avoids extra HTTP calls
            await tmdb_streaming.discover_tmdb_streaming_titles(8, "series", "US")
            self.assertEqual(len(calls), 5)

            movie_items = await tmdb_streaming.discover_tmdb_streaming_titles(8, "movie", "US")
            self.assertEqual(len(movie_items), 3)
            self.assertEqual(calls[5][0], "https://api.tmdb.org/3/discover/movie")
            self.assertEqual(calls[5][1]["with_original_language"], "ja")
            self.assertNotIn("with_origin_country", calls[5][1])

        # Mapping checks: TV ID lowest tracker ID wins; non-Kitsu & unmapped drop
        self.db.fribb_mappings.insert_many(
            [
                {"tmdb_tv_id": "501", "kitsu_id": "99", "mal_id": "999", "anilist_id": "999"},
                {"tmdb_tv_id": "501", "kitsu_id": "11", "mal_id": "111", "anilist_id": "111"},
                {"tmdb_tv_id": "502", "mal_id": "222", "anilist_id": "222"},
            ]
        )
        raw_for_map = [
            {"id": 501, "tmdb_id": 501, "mediatype": "tv", "title": "Season 1 Lowest", "poster": "https://image.tmdb.org/t/p/w500/a.jpg", "year": 2020, "adult": False},
            {"id": 502, "tmdb_id": 502, "mediatype": "tv", "title": "No Kitsu", "poster": "", "year": 2020, "adult": False},
            {"id": 503, "tmdb_id": 503, "mediatype": "tv", "title": "Unmapped", "poster": "", "year": 2020, "adult": False},
        ]
        mapped, _, _ = custom_catalog.map_mdblist_items_via_fribb(raw_for_map, fribb_col=self.db.fribb_mappings)
        kitsu_only = [m for m in mapped if m.get("kitsu_id")]
        self.assertEqual(len(kitsu_only), 1)
        self.assertEqual(kitsu_only[0]["kitsu_id"], "11")

    async def test_enrichment_50_batch_ttl_indexes_retries_filters_and_live_route(self):
        # Verify TTL index is on purge_at, NOT expires_at
        self.db.tmdb_anilist_enrichment_cache.create_index("key", unique=True)
        self.db.tmdb_anilist_enrichment_cache.create_index("purge_at", expireAfterSeconds=0)
        idx_info = self.db.tmdb_anilist_enrichment_cache.index_information()
        ttl_fields = [info["key"][0][0] for info in idx_info.values() if "expireAfterSeconds" in info]
        self.assertEqual(ttl_fields, ["purge_at"])

        # Seed 55 Kitsu cards with AniList IDs 1..55 so 2 batches (50 + 5) run,
        # plus card 56 (genuine AniList no-match, adult TMDB), plus card 57 (only MAL ID)
        providers_doc = [{"provider_id": 8, "provider_name": "Netflix"}]
        future = datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=12)
        self.db.tmdb_providers_cache.insert_many(
            [
                {"media": "series", "region": "US", "expires_at": future, "providers": providers_doc},
                {"media": "series", "region": "JP", "expires_at": future, "providers": providers_doc},
            ]
        )

        us_items = []
        for idx in range(1, 57):
            us_items.append(
                {
                    "id": idx,
                    "tmdb_id": idx,
                    "mediatype": "tv",
                    "title": f"Show {idx}" if idx != 56 else "Adult NonMatch",
                    "poster": f"https://image.tmdb.org/t/p/w500/{idx}.jpg",
                    "year": 2024,
                    "adult": idx == 1,
                }
            )
            al_id = 1000 + idx
            self.db.fribb_mappings.insert_one({"tmdb_tv_id": str(idx), "kitsu_id": str(idx), "anilist_id": str(al_id)})
        # Title 57: Kitsu + MAL ID only (no anilist_id) enriched via idMal_in
        us_items.append({"id": 57, "tmdb_id": 57, "mediatype": "tv", "title": "MAL Fallback Show", "poster": "https://image.tmdb.org/t/p/w500/57.jpg", "year": 2024, "adult": False})
        self.db.fribb_mappings.insert_one({"tmdb_tv_id": "57", "kitsu_id": "57", "mal_id": "7757"})

        # Region JP has a distinct 1-title list
        self.db.fribb_mappings.insert_one({"tmdb_tv_id": "999", "kitsu_id": "999", "anilist_id": "1999"})
        self.db.tmdb_discover_cache.insert_many(
            [
                {"provider_id": 8, "media": "series", "region": "US", "expires_at": future, "items": us_items},
                {
                    "provider_id": 8,
                    "media": "series",
                    "region": "JP",
                    "expires_at": future,
                    "items": [{"id": 999, "tmdb_id": 999, "mediatype": "tv", "title": "JP Exclusive", "poster": "https://image.tmdb.org/t/p/w500/jp.jpg", "year": 2024, "adult": False}],
                },
            ]
        )

        # Fail 1st batch initially on empty cache -> HTTP empty + private, no-store
        gql_mode = {"step": "fail_first"}

        async def _fake_gql(_token, query, variables=None):
            ids = variables.get("ids") or variables.get("malIds") or []
            if gql_mode["step"] == "fail_first":
                return {"errors": [{"message": "Rate limit"}], "data": None}
            if gql_mode["step"] == "fail_second" and len(ids) < 50:
                raise TimeoutError("AniList batch 2 timed out")
            if gql_mode["step"] == "fail_all_refresh":
                raise TimeoutError("AniList refresh failed")
            if variables.get("malIds"):
                return {
                    "data": {
                        "Page": {
                            "media": [
                                {"id": 8857, "idMal": mid, "genres": ["Action"], "tags": [{"name": "Mecha", "rank": 80}], "description": "secret_spoiler_kw", "startDate": {"year": 2024}, "isAdult": False}
                                for mid in ids
                            ]
                        }
                    }
                }
            media = []
            for aid in ids:
                if aid == 1056 or aid == 1999:
                    if aid == 1999:
                        media.append({"id": 1999, "genres": ["Action"], "tags": [], "description": "JP show", "startDate": {"year": 2024}, "isAdult": False})
                    continue  # 1056 genuinely omitted -> no-match
                tags = [{"name": "Gore", "rank": 90}] if aid == 1003 else [{"name": "Magic", "rank": 80}]
                genres = ["Ecchi"] if aid == 1002 else ["Adventure"]
                desc = "contains secret_spoiler_kw in synopsis" if aid == 1004 else "normal synopsis"
                media.append(
                    {
                        "id": aid,
                        "genres": genres,
                        "tags": tags,
                        "description": desc,
                        "startDate": {"year": 2024, "month": 1, "day": 1},
                        "isAdult": False,
                    }
                )
            return {"data": {"Page": {"media": media}}}

        user_us = {
            "uid": "user_8",
            "manifest_token": "tok_stream",
            "content_region": "US",
            "hide_nsfw": True,
            "excluded_genres": ["Ecchi"],
            "excluded_tags": ["Gore"],
            "excluded_keywords": ["secret_spoiler_kw"],
            "custom_catalogs": [
                {"id": "anisync_custom_aaaaaaaa", "kind": "tmdb_streaming", "name": "Anime on Netflix", "params": {"provider_id": 8, "media": "series"}},
            ],
        }
        user_jp = {**user_us, "content_region": "JP"}
        active_user = {"current": user_us}

        with (
            patch.object(tmdb_streaming, "db", self.db),
            patch("app.routes.catalog.custom.db", self.db),
            patch("app.routes.catalog.custom.anilist_api._gql", AsyncMock(side_effect=_fake_gql)),
            patch("app.services.recommendations.shared_cache.quota", self.db.quota),
            patch("app.routes.catalog.resolve_install", side_effect=lambda _u: SimpleNamespace(user=active_user["current"], legacy=False, notice_only=False, has_notice=False)),
            patch("app.routes.catalog.get_user", side_effect=lambda _u: active_user["current"]),
            patch("app.routes.catalog.custom.format_catalog_metas_async", AsyncMock(side_effect=lambda metas, *_a: metas)),
        ):
            tc = self.app.test_client()

            # 1. Empty cache + failed first batch -> empty response, private, no-store, nothing cached
            resp_fail = await tc.get("/tok_stream/catalog/anime/anisync_custom_aaaaaaaa.json")
            self.assertEqual(resp_fail.status_code, 200)
            self.assertEqual(resp_fail.headers["Cache-Control"], "private, no-store")
            self.assertEqual((await resp_fail.get_json())["metas"], [])
            self.assertEqual(self.db.tmdb_anilist_enrichment_cache.count_documents({}), 0)
            self.assertEqual(self.db.custom_catalog_cache.count_documents({}), 0)

            # 2. Partial batch failure: batch 1 (50 matches) succeeds and IS cached; batch 2 fails -> still empty/no-store
            gql_mode["step"] = "fail_second"
            resp_part = await tc.get("/tok_stream/catalog/anime/anisync_custom_aaaaaaaa.json")
            self.assertEqual(resp_part.status_code, 200)
            self.assertEqual(resp_part.headers["Cache-Control"], "private, no-store")
            self.assertEqual((await resp_part.get_json())["metas"], [])
            self.assertEqual(self.db.tmdb_anilist_enrichment_cache.count_documents({}), 50)

            # 3. Succeeds now: filters exclude 1(TMDB adult=True + AL isAdult=False!), 2(Ecchi), 3(Gore), 4(keyword),
            # preserves genuine no-match 56; total remaining = 56 - 4 = 52!
            gql_mode["step"] = "ok"
            p1 = await tc.get("/tok_stream/catalog/anime/anisync_custom_aaaaaaaa.json?limit=30")
            self.assertEqual(p1.status_code, 200)
            self.assertIn("public, max-age=300", p1.headers["Cache-Control"])
            metas_p1 = (await p1.get_json())["metas"]
            p2 = await tc.get("/tok_stream/catalog/anime/anisync_custom_aaaaaaaa/skip=30.json?limit=30")
            metas_p2 = (await p2.get_json())["metas"]
            seen_ids = [m["id"] for m in metas_p1 + metas_p2]
            self.assertEqual(len(seen_ids), 52)
            self.assertNotIn("kitsu:1", seen_ids)  # adult from TMDB stayed adult!
            self.assertNotIn("kitsu:2", seen_ids)  # Ecchi excluded
            self.assertNotIn("kitsu:3", seen_ids)  # Gore excluded
            self.assertNotIn("kitsu:4", seen_ids)  # description keyword excluded
            self.assertNotIn("kitsu:57", seen_ids) # MAL-only mapping enriched via idMal_in and excluded by keyword
            self.assertIn("kitsu:56", seen_ids)    # genuine no-match kept

            # 4. Region change uses JP items without custom_catalog_cache interference
            active_user["current"] = user_jp
            resp_jp = await tc.get("/tok_stream/catalog/anime/anisync_custom_aaaaaaaa.json")
            self.assertEqual([m["id"] for m in (await resp_jp.get_json())["metas"]], ["kitsu:999"])
            self.assertEqual(self.db.custom_catalog_cache.count_documents({}), 0)

            # 5. Advance past 12h so cached enrichment is stale; refresh fails -> serves stale with private, no-store
            active_user["current"] = user_us
            past = datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=13)
            self.db.tmdb_anilist_enrichment_cache.update_many({}, {"$set": {"expires_at": past}})
            gql_mode["step"] = "fail_all_refresh"
            resp_stale = await tc.get("/tok_stream/catalog/anime/anisync_custom_aaaaaaaa.json?limit=5")
            self.assertEqual(resp_stale.status_code, 200)
            self.assertEqual(resp_stale.headers["Cache-Control"], "private, no-store")
            self.assertEqual(len((await resp_stale.get_json())["metas"]), 5)

            # Retry succeeds on next call once AniList recovers
            gql_mode["step"] = "ok"
            resp_recovered = await tc.get("/tok_stream/catalog/anime/anisync_custom_aaaaaaaa.json?limit=5")
            self.assertIn("public, max-age=300", resp_recovered.headers["Cache-Control"])
