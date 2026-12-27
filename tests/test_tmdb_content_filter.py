import tests  # noqa: F401  isort: skip

import asyncio
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock, patch

import mongomock
from werkzeug.datastructures import MultiDict

from app.factory import create_app
from app.routes.catalog.custom import handle_custom_catalog
from app.routes.catalog.discovery.handler import handle_discovery_catalog
from app.routes.catalog.recommendations import handle_recommendations_catalog
from app.routes.catalog.sorting import apply_content_filters
from app.routes.ui.config_form import handle_configure_form
from app.services import tmdb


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
