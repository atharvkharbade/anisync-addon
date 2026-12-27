import tests  # noqa: F401  isort: skip

import asyncio
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import mongomock

from app.routes.catalog import custom as custom_catalog
from app.services import tmdb_streaming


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


if __name__ == "__main__":
    unittest.main()
