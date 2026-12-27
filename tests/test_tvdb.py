"""Unit and regression tests for TheTVDB v4 API provider (app/services/tvdb.py)."""

import tests  # noqa: F401  isort: skip

import asyncio
import base64
import json
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

from app.services.tvdb import (
    fetch_tvdb_artworks,
    get_valid_token,
    invalidate_token,
    pick_tvdb_background,
    _resolve_tvdb_remote_id_with_status,
)
import app.services.tvdb as tvdb_module



async def resolve_tvdb_remote_id(imdb_id, client, token):
    entity_type, entity_id, _ = await _resolve_tvdb_remote_id_with_status(imdb_id, client, token)
    return entity_type, entity_id

def _fake_jwt(exp_timestamp: int) -> str:
    header = base64.urlsafe_b64encode(b'{"alg":"HS256","typ":"JWT"}').decode().rstrip("=")
    payload = base64.urlsafe_b64encode(json.dumps({"exp": exp_timestamp}).encode()).decode().rstrip("=")
    sig = "fake_signature"
    return f"{header}.{payload}.{sig}"


def _resp(status, data=None):
    r = MagicMock(status_code=status)
    r.json.return_value = data if data is not None else {}
    return r


class TestTVDBAuth(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tvdb_module._mem_token = None
        tvdb_module._mem_exp = None
        tvdb_module._login_blocked_until = None

        self.col_auth = MagicMock()
        self.col_auth.find_one.return_value = None
        self.col_meta = MagicMock()
        self.col_meta.find_one.return_value = None
        self.col_remote = MagicMock()
        self.col_remote.find_one.return_value = None

        def get_col(name):
            if name == "tvdb_auth":
                return self.col_auth
            elif name == "tvdb_remote_ids":
                return self.col_remote
            return self.col_meta

        self.db = MagicMock()
        self.db.get_collection.side_effect = get_col

        self.patches = [
            patch("app.services.db.db", self.db),
            patch("app.services.tvdb.Config.TVDB_API_KEY", "test-project-key"),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        tvdb_module._mem_token = None
        tvdb_module._mem_exp = None
        tvdb_module._login_blocked_until = None

    async def test_successful_login_and_token_caching(self):
        client = AsyncMock()
        exp_ts = int((datetime.now(UTC) + timedelta(days=30)).timestamp())
        fake_token = _fake_jwt(exp_ts)
        client.post.return_value = _resp(200, {"data": {"token": fake_token}})

        with patch("app.services.tvdb.get_client", return_value=client):
            token = await get_valid_token()

        self.assertEqual(token, fake_token)
        self.assertEqual(client.post.call_count, 1)
        self.col_auth.update_one.assert_called_once()
        self.assertEqual(tvdb_module._mem_token, fake_token)

        # Second call uses in-memory cache without hitting HTTP or Mongo
        with patch("app.services.tvdb.get_client", return_value=client):
            token2 = await get_valid_token()
        self.assertEqual(token2, fake_token)
        self.assertEqual(client.post.call_count, 1)

    async def test_mongo_token_loaded_when_memory_empty(self):
        exp_dt = datetime.now(UTC) + timedelta(days=15)
        self.col_auth.find_one.return_value = {
            "_id": "auth_token",
            "token": "mongo-token-123",
            "expires_at": exp_dt,
        }
        client = AsyncMock()
        with patch("app.services.tvdb.get_client", return_value=client):
            token = await get_valid_token()

        self.assertEqual(token, "mongo-token-123")
        self.assertEqual(client.post.call_count, 0)
        self.assertEqual(tvdb_module._mem_token, "mongo-token-123")

    async def test_failed_login_blocks_for_10_minutes(self):
        client = AsyncMock()
        client.post.return_value = _resp(401, {"status": "error"})

        with patch("app.services.tvdb.get_client", return_value=client):
            token = await get_valid_token()

        self.assertIsNone(token)
        self.assertEqual(client.post.call_count, 1)
        self.assertIsNotNone(tvdb_module._login_blocked_until)

        # Subsequent call is blocked immediately without network call
        with patch("app.services.tvdb.get_client", return_value=client):
            token2 = await get_valid_token()
        self.assertIsNone(token2)
        self.assertEqual(client.post.call_count, 1)

    async def test_invalidate_token_clears_memory_and_mongo(self):
        tvdb_module._mem_token = "old-token"
        tvdb_module._mem_exp = datetime.now(UTC) + timedelta(days=5)

        invalidate_token()

        self.assertIsNone(tvdb_module._mem_token)
        self.assertIsNone(tvdb_module._mem_exp)
        self.col_auth.delete_one.assert_called_once_with({"_id": "auth_token"})


class TestArtworkRanking(unittest.TestCase):
    def test_ranking_textless_over_text_overlays(self):
        arts = [
            {"image": "http://img1.jpg", "score": 9000, "includesText": True, "language": "eng", "width": 1920},
            {"image": "http://img2.jpg", "score": 5000, "includesText": False, "language": "eng", "width": 1920},
        ]
        # Textless (False) should beat higher-scored image with text (True)
        best = pick_tvdb_background(arts)
        self.assertEqual(best, "http://img2.jpg")

    def test_ranking_language_preference(self):
        arts = [
            {"image": "http://other.jpg", "score": 1000, "includesText": False, "language": "fra", "width": 1920},
            {"image": "http://jpn.jpg", "score": 1000, "includesText": False, "language": "jpn", "width": 1920},
            {"image": "http://eng.jpg", "score": 1000, "includesText": False, "language": "eng", "width": 1920},
            {"image": "http://neutral.jpg", "score": 1000, "includesText": False, "language": None, "width": 1920},
        ]
        # Neutral > eng > jpn > other
        best = pick_tvdb_background(arts)
        self.assertEqual(best, "http://neutral.jpg")

    def test_ranking_score_tiebreaker(self):
        arts = [
            {"image": "http://score10.jpg", "score": 10, "includesText": False, "language": "eng", "width": 1920},
            {"image": "http://score100.jpg", "score": 100, "includesText": False, "language": "eng", "width": 1920},
        ]
        best = pick_tvdb_background(arts)
        self.assertEqual(best, "http://score100.jpg")

    def test_exclusion_of_low_resolution_images(self):
        arts = [
            {"image": "http://lowres.jpg", "score": 99999, "includesText": False, "language": None, "width": 1024},
            {"image": "http://hires.jpg", "score": 100, "includesText": False, "language": None, "width": 1920},
        ]
        best = pick_tvdb_background(arts)
        self.assertEqual(best, "http://hires.jpg")


class TestMovieResolutionAndArtworks(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tvdb_module._mem_token = "valid-test-token"
        tvdb_module._mem_exp = datetime.now(UTC) + timedelta(days=10)
        tvdb_module._login_blocked_until = None

        self.col_auth = MagicMock()
        self.col_auth.find_one.return_value = None
        self.col_meta = MagicMock()
        self.col_meta.find_one.return_value = None
        self.col_remote = MagicMock()
        self.col_remote.find_one.return_value = None

        def get_col(name):
            if name == "tvdb_auth":
                return self.col_auth
            elif name == "tvdb_remote_ids":
                return self.col_remote
            return self.col_meta

        self.db = MagicMock()
        self.db.get_collection.side_effect = get_col

        self.patches = [
            patch("app.services.db.db", self.db),
            patch("app.services.tvdb.Config.TVDB_API_KEY", "test-project-key"),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        tvdb_module._mem_token = None
        tvdb_module._mem_exp = None
        tvdb_module._login_blocked_until = None

    async def test_resolve_remote_id_movie_entity(self):
        client = AsyncMock()
        client.get.return_value = _resp(200, {
            "status": "success",
            "data": [{"movie": {"id": 197, "name": "Your Name"}}]
        })

        entity_type, entity_id = await resolve_tvdb_remote_id("tt5311514", client, "token")
        self.assertEqual(entity_type, "movie")
        self.assertEqual(entity_id, "197")
        self.col_remote.update_one.assert_called_once()

    async def test_resolve_remote_id_series_entity(self):
        client = AsyncMock()
        client.get.return_value = _resp(200, {
            "status": "success",
            "data": [{"series": {"id": 267440, "name": "Attack on Titan"}}]
        })

        entity_type, entity_id = await resolve_tvdb_remote_id("tt2560140", client, "token")
        self.assertEqual(entity_type, "series")
        self.assertEqual(entity_id, "267440")

    async def test_resolve_remote_id_not_found_caches_miss(self):
        client = AsyncMock()
        client.get.return_value = _resp(200, {"status": "success", "data": None})

        entity_type, entity_id = await resolve_tvdb_remote_id("tt9999999", client, "token")
        self.assertIsNone(entity_type)
        self.assertIsNone(entity_id)
        # Miss cached for 1 day
        self.col_remote.update_one.assert_called_once()
        args = self.col_remote.update_one.call_args[0]
        self.assertIsNone(args[1]["$set"]["entity_type"])

    async def test_fetch_tvdb_artworks_movie_calls_extended(self):
        client = AsyncMock()
        # Mock remote ID resolution hit
        self.col_remote.find_one.return_value = {
            "imdb_id": "tt5311514",
            "entity_type": "movie",
            "entity_id": "197",
            "expires_at": datetime.now(UTC) + timedelta(days=10),
        }
        # Mock movie extended artworks response
        client.get.return_value = _resp(200, {
            "data": {
                "artworks": [
                    {"id": 1, "image": "http://movie_bg.jpg", "type": 15, "width": 1920, "score": 500, "includesText": False},
                    {"id": 2, "image": "http://poster.jpg", "type": 14, "width": 1000, "score": 200, "includesText": False},
                ]
            }
        })

        with patch("app.services.tvdb.get_client", return_value=client):
            res = await fetch_tvdb_artworks("movies", "tt5311514")

        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["image"], "http://movie_bg.jpg")
        self.assertEqual(res[0]["type"], 15)
        # Verify requested URL was /v4/movies/197/extended
        url_called = client.get.call_args[0][0]
        self.assertTrue(url_called.endswith("/v4/movies/197/extended"))

    async def test_401_retry_logic(self):
        client = AsyncMock()
        exp_ts = int((datetime.now(UTC) + timedelta(days=30)).timestamp())
        fake_token = _fake_jwt(exp_ts)
        client.post.return_value = _resp(200, {"data": {"token": fake_token}})

        # First artwork GET returns 401, second GET returns 200
        client.get.side_effect = [
            _resp(401),
            _resp(200, {
                "data": {
                    "artworks": [
                        {"id": 1, "image": "http://series_bg.jpg", "type": 3, "width": 1920, "score": 100, "includesText": False}
                    ]
                }
            })
        ]

        with patch("app.services.tvdb.get_client", return_value=client):
            res = await fetch_tvdb_artworks("tv", "267440")

        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["image"], "http://series_bg.jpg")
        self.assertEqual(client.get.call_count, 2)
        # Login was called once during retry
        self.assertEqual(client.post.call_count, 1)


class TestBackdropCascade(unittest.TestCase):
    def test_cascade_uses_tvdb_api_when_present(self):
        from app.routes.meta.stremio import map_kitsu_to_stremio

        kitsu_data = {
            "data": {
                "id": "7442",
                "attributes": {
                    "canonicalTitle": "Attack on Titan",
                    "subtype": "tv",
                    "posterImage": {"original": "http://kitsu_poster.jpg"},
                    "coverImage": {"original": "http://kitsu_cover.jpg"},
                }
            }
        }
        anizp_data = {
            "images": [
                {"coverType": "Fanart", "url": "http://anizip_fanart.jpg"}
            ]
        }
        cinemeta_data = {"background": "http://cinemeta_bg.jpg"}
        tvdb_data = [
            {"image": "http://tvdb_api_bg.jpg", "type": 3, "score": 9999, "width": 1920, "includesText": False, "language": None}
        ]

        meta = map_kitsu_to_stremio(
            kitsu_data,
            meta_id="kitsu:7442",
            anizp_data=anizp_data,
            cinemeta_data=cinemeta_data,
            tvdb_data=tvdb_data,
            backdrop_provider="tvdb",
        )
        self.assertEqual(meta.get("background"), "http://tvdb_api_bg.jpg")

    def test_cascade_falls_back_to_anizip_fanart_when_tvdb_empty(self):
        from app.routes.meta.stremio import map_kitsu_to_stremio

        kitsu_data = {
            "data": {
                "id": "7442",
                "attributes": {
                    "canonicalTitle": "Attack on Titan",
                    "subtype": "tv",
                    "posterImage": {"original": "http://kitsu_poster.jpg"},
                    "coverImage": {"original": "http://kitsu_cover.jpg"},
                }
            }
        }
        anizp_data = {
            "images": [
                {"coverType": "Fanart", "url": "http://anizip_fanart.jpg"}
            ]
        }
        cinemeta_data = {"background": "http://cinemeta_bg.jpg"}
        tvdb_data = []

        meta = map_kitsu_to_stremio(
            kitsu_data,
            meta_id="kitsu:7442",
            anizp_data=anizp_data,
            cinemeta_data=cinemeta_data,
            tvdb_data=tvdb_data,
            backdrop_provider="tvdb",
        )
        self.assertEqual(meta.get("background"), "http://anizip_fanart.jpg")

    def test_cascade_falls_back_to_cinemeta_and_kitsu_when_tvdb_and_anizip_missing(self):
        from app.routes.meta.stremio import map_kitsu_to_stremio

        kitsu_data = {
            "data": {
                "id": "7442",
                "attributes": {
                    "canonicalTitle": "Attack on Titan",
                    "subtype": "tv",
                    "posterImage": {"original": "http://kitsu_poster.jpg"},
                    "coverImage": {"original": "http://kitsu_cover.jpg"},
                }
            }
        }
        anizp_data = {"images": []}
        cinemeta_data = {"background": "http://cinemeta_bg.jpg"}
        tvdb_data = []

        meta = map_kitsu_to_stremio(
            kitsu_data,
            meta_id="kitsu:7442",
            anizp_data=anizp_data,
            cinemeta_data=cinemeta_data,
            tvdb_data=tvdb_data,
            backdrop_provider="tvdb",
        )
        # In BACKDROP_ORDER, "tvdb" order is ["tvdb", "cinemeta", "fanarttv", "kitsu", "simkl", "anilist"]
        self.assertEqual(meta.get("background"), "http://cinemeta_bg.jpg")


class TestTrimKeepsUnknownWidth(unittest.TestCase):
    def test_missing_width_is_not_dropped_by_picker(self):
        from app.services.tvdb import _trim_artworks, pick_tvdb_background

        trimmed = _trim_artworks(
            [{"type": 3, "image": "https://artworks.thetvdb.com/a.jpg", "score": 5, "includesText": False}], {3}
        )
        self.assertIsNone(trimmed[0]["width"])
        self.assertEqual(pick_tvdb_background(trimmed), "https://artworks.thetvdb.com/a.jpg")


class TestPurgeAtMigration(unittest.TestCase):
    def test_migration_drops_ttl_index_handles_operation_failure_and_backfills_idempotently(self):
        from pymongo.errors import OperationFailure
        from app.services.db.connection import (
            META_TTL_MIGRATION_COLLECTIONS,
            PURGE_RETENTION_DAYS,
            _migrate_collection_to_purge_at,
        )

        self.assertEqual(
            set(META_TTL_MIGRATION_COLLECTIONS),
            {
                "tvdb_meta_cache",
                "fanart_meta_cache",
                "cinemeta_meta_cache",
                "kitsu_meta_cache",
                "tvdb_translation_cache",
                "tvdb_posters_cache",
                "tvdb_episodes_cache",
            },
        )

        now = datetime(2026, 11, 12, 10, 0, 0)
        col = MagicMock()
        col.index_information.return_value = {
            "_id_": {"key": [("_id", 1)]},
            "expires_at_1": {"key": [("expires_at", 1)], "expireAfterSeconds": 0},
        }
        # Simulate concurrent worker drop race
        col.drop_index.side_effect = OperationFailure("index not found")

        _migrate_collection_to_purge_at(col, now)

        col.drop_index.assert_called_once_with("expires_at_1")
        self.assertEqual(col.update_many.call_count, 2)

        first_filter, first_update = col.update_many.call_args_list[0][0]
        self.assertEqual(first_filter, {"purge_at": {"$exists": False}, "expires_at": {"$type": "date"}})
        self.assertEqual(
            first_update,
            [
                {
                    "$set": {
                        "purge_at": {
                            "$dateAdd": {
                                "startDate": "$expires_at",
                                "unit": "day",
                                "amount": PURGE_RETENTION_DAYS,
                            }
                        }
                    }
                }
            ],
        )

        second_filter, second_update = col.update_many.call_args_list[1][0]
        self.assertEqual(second_filter, {"purge_at": {"$exists": False}})
        self.assertEqual(second_update, {"$set": {"purge_at": now + timedelta(days=PURGE_RETENTION_DAYS)}})

        col.create_index.assert_called_once_with("purge_at", expireAfterSeconds=0)

        # Idempotent re-run: expires_at_1 already absent, non-TTL index not dropped
        col.reset_mock()
        col.drop_index.side_effect = None
        col.index_information.return_value = {
            "_id_": {"key": [("_id", 1)]},
            "expires_at_1": {"key": [("expires_at", 1)]},  # no expireAfterSeconds
            "purge_at_1": {"key": [("purge_at", 1)], "expireAfterSeconds": 0},
        }
        _migrate_collection_to_purge_at(col, now)
        col.drop_index.assert_not_called()
        col.create_index.assert_called_once_with("purge_at", expireAfterSeconds=0)


class TestLanguagesAndMetaProviders(unittest.TestCase):
    def test_language_normalization_and_codes(self):
        from app.lib.languages import (
            get_anizp_language_key,
            get_tvdb_language_codes,
            normalize_metadata_language,
        )

        self.assertEqual(normalize_metadata_language(None), "eng")
        self.assertEqual(normalize_metadata_language("unknown"), "eng")
        self.assertEqual(normalize_metadata_language("fr"), "fra")
        # TheTVDB: pt = Portuguese - Brazil, por = Portuguese - Portugal
        self.assertEqual(normalize_metadata_language("pt-BR"), "pt")
        self.assertEqual(normalize_metadata_language("pt-PT"), "por")
        self.assertEqual(get_tvdb_language_codes("pt"), ("pt", "por"))
        self.assertEqual(get_tvdb_language_codes("por"), ("por", "pt"))
        self.assertEqual(get_tvdb_language_codes("fra"), ("fra", None))
        self.assertEqual(get_anizp_language_key("fra"), "fr")
        self.assertEqual(get_anizp_language_key("pt"), "pt-BR")
        self.assertEqual(get_anizp_language_key("por"), "pt")

    def test_tvdb_preset_and_custom_provider(self):
        from app.lib.meta_providers import get_effective_meta_providers

        eff_preset = get_effective_meta_providers({"metadata_provider": "tvdb", "metadata_language": "fra"})
        self.assertEqual(
            eff_preset,
            {
                "synopsis": "tvdb",
                "episodes": "tvdb",
                "poster": "tvdb",
                "backdrop": "tvdb",
                "airing": "anilist",
                "language": "fra",
            },
        )

        eff_custom = get_effective_meta_providers(
            {
                "metadata_provider": "custom",
                "meta_synopsis_provider": "tvdb",
                "meta_episodes_provider": "tvdb",
                "meta_poster_provider": "tvdb",
                "meta_backdrop_provider": "tvdb",
                "metadata_language": "pt",
            }
        )
        self.assertEqual(eff_custom["synopsis"], "tvdb")
        self.assertEqual(eff_custom["episodes"], "tvdb")
        self.assertEqual(eff_custom["poster"], "tvdb")
        self.assertEqual(eff_custom["backdrop"], "tvdb")
        self.assertEqual(eff_custom["language"], "pt")


class TestCacheShieldSWRAndFallback(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        import app.routes.meta.fetchers as fetchers_mod
        import app.services.fanart as fanart_mod

        tvdb_module._mem_token = "valid-test-token"
        tvdb_module._mem_exp = datetime.now(UTC) + timedelta(days=10)
        tvdb_module._login_blocked_until = None
        tvdb_module._inflight.clear()
        tvdb_module._background_tasks.clear()
        fanart_mod._inflight.clear()
        fanart_mod._background_tasks.clear()
        fetchers_mod._inflight.clear()
        fetchers_mod._background_tasks.clear()

        self.cols = {}
        self.db = MagicMock()

        def get_col(name):
            if name not in self.cols:
                c = MagicMock()
                c.find_one.return_value = None
                self.cols[name] = c
            return self.cols[name]

        self.db.get_collection.side_effect = get_col

        self.patches = [
            patch("app.services.db.db", self.db),
            patch("app.services.tvdb.Config.TVDB_API_KEY", "test-tvdb-key"),
            patch("app.services.fanart.Config.FANART_API_KEY", "test-fanart-key"),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        import app.routes.meta.fetchers as fetchers_mod
        import app.services.fanart as fanart_mod

        for p in self.patches:
            p.stop()
        tvdb_module._mem_token = None
        tvdb_module._mem_exp = None
        tvdb_module._inflight.clear()
        tvdb_module._background_tasks.clear()
        fanart_mod._inflight.clear()
        fanart_mod._background_tasks.clear()
        fetchers_mod._inflight.clear()
        fetchers_mod._background_tasks.clear()

    async def test_tvdb_swr_purge_at_and_429_fallback(self):
        from app.services.tvdb import fetch_tvdb_translation

        now = datetime.now(UTC).replace(tzinfo=None)
        stale_doc = {
            "kind": "tv",
            "ext_id": "79481",
            "lang": "fra",
            "data": {"name": "Bleach FR Stale", "overview": "Ancien resume", "language": "fra"},
            "expires_at": now - timedelta(hours=1),
            "purge_at": now + timedelta(days=10),
        }
        self.cols["tvdb_translation_cache"] = MagicMock()
        self.cols["tvdb_translation_cache"].find_one.return_value = stale_doc

        client = AsyncMock()
        client.get.return_value = _resp(
            200, {"data": {"name": "Bleach FR Fresh", "overview": "Nouveau resume", "language": "fra"}}
        )

        with patch("app.services.tvdb.get_client", return_value=client):
            res = await fetch_tvdb_translation("tv", "79481", "fra")
            self.assertEqual(res["name"], "Bleach FR Stale")
            # Let background SWR refresh task complete
            if tvdb_module._background_tasks:
                await asyncio.gather(*list(tvdb_module._background_tasks), return_exceptions=True)

        self.assertEqual(client.get.call_count, 1)
        upsert_set = self.cols["tvdb_translation_cache"].update_one.call_args[0][1]["$set"]
        self.assertEqual(upsert_set["data"]["name"], "Bleach FR Fresh")
        self.assertEqual(upsert_set["purge_at"] - upsert_set["expires_at"], timedelta(days=30))
        self.assertEqual(len(tvdb_module._inflight), 0)
        self.assertEqual(len(tvdb_module._background_tasks), 0)

        # Past purge_at is a full miss, and 429 falls back when stale exists before purge_at
        self.cols["tvdb_translation_cache"].update_one.reset_mock()
        stale_doc["purge_at"] = now - timedelta(minutes=1)
        client.get.return_value = _resp(429)
        with patch("app.services.tvdb.get_client", return_value=client):
            res_purged = await fetch_tvdb_translation("tv", "79481", "fra")
        self.assertEqual(res_purged, {})

        # Legacy doc without purge_at triggers 429 fallback
        self.cols["tvdb_translation_cache"].find_one.return_value = {
            "data": {"name": "Legacy Stale", "overview": "Old", "language": "fra"},
            "expires_at": now - timedelta(hours=2),
        }
        with patch("app.services.tvdb.get_client", return_value=client):
            res_429 = await fetch_tvdb_translation("tv", "79481", "fra")
        self.assertEqual(res_429["name"], "Legacy Stale")
        self.cols["tvdb_translation_cache"].update_one.assert_not_called()

    async def test_two_caller_short_timeout_asyncio_shield_tvdb(self):
        from app.services.tvdb import fetch_tvdb_translation

        gate = asyncio.Event()
        calls = 0

        async def slow_get(url, headers=None, timeout=None):
            nonlocal calls
            calls += 1
            await gate.wait()
            return _resp(200, {"data": {"name": "Shielded FR", "overview": "OK", "language": "fra"}})

        client = AsyncMock()
        client.get.side_effect = slow_get

        with patch("app.services.tvdb.get_client", return_value=client):
            # Caller 1 has a very short timeout and bails out early
            with patch.dict(tvdb_module._await_inflight.__kwdefaults__, {"timeout": 0.03}):
                t1 = asyncio.create_task(fetch_tvdb_translation("tv", "99123", "fra"))
                # Yield so t1 enters _await_inflight with 0.03s timeout and creates the _inflight task
                await asyncio.sleep(0.01)
            # Caller 2 joins the same in-flight fetch with normal timeout
            t2 = asyncio.create_task(fetch_tvdb_translation("tv", "99123", "fra"))

            res1 = await t1
            self.assertEqual(res1, {})
            # Shared task must STILL be alive and not cancelled
            self.assertIn(("translation", "tv", "99123", "fra"), tvdb_module._inflight)
            shared_task = tvdb_module._inflight[("translation", "tv", "99123", "fra")]
            self.assertFalse(shared_task.cancelled())

            gate.set()
            res2 = await t2

        self.assertEqual(res2["name"], "Shielded FR")
        self.assertEqual(calls, 1)
        self.cols["tvdb_translation_cache"].update_one.assert_called_once()
        self.assertEqual(len(tvdb_module._inflight), 0)

    async def test_two_caller_short_timeout_asyncio_shield_fanart_and_fetchers(self):
        import app.routes.meta.fetchers as fetchers_mod
        import app.services.fanart as fanart_mod

        # Fanart two-caller shield + purge_at + SWR
        fanart_gate = asyncio.Event()
        fanart_calls = 0

        async def slow_fanart(url, headers=None, timeout=None):
            nonlocal fanart_calls
            fanart_calls += 1
            await fanart_gate.wait()
            return _resp(200, {"showbackground": [{"url": "https://fanart/bg.jpg", "lang": "", "likes": "5"}]})

        f_client = AsyncMock()
        f_client.get.side_effect = slow_fanart
        with patch("app.services.fanart.get_client", return_value=f_client):
            with patch.object(fanart_mod, "_INFLIGHT_TIMEOUT_SECONDS", 0.03):
                ft1 = asyncio.create_task(fanart_mod.fetch_fanart("tv", "555"))
                await asyncio.sleep(0.01)
            ft2 = asyncio.create_task(fanart_mod.fetch_fanart("tv", "555"))
            f_res1 = await ft1
            self.assertEqual(f_res1, {})
            fanart_gate.set()
            f_res2 = await ft2

        self.assertIn("showbackground", f_res2)
        self.assertEqual(fanart_calls, 1)
        f_set = self.cols["fanart_meta_cache"].update_one.call_args[0][1]["$set"]
        self.assertEqual(f_set["purge_at"] - f_set["expires_at"], timedelta(days=30))
        self.assertEqual(len(fanart_mod._inflight), 0)
        self.assertEqual(len(fanart_mod._background_tasks), 0)

        # Fetchers (Cinemeta + Kitsu) purge_at + 429 fallback + shield
        now = datetime.now(UTC).replace(tzinfo=None)
        self.cols["cinemeta_meta_cache"] = MagicMock()
        self.cols["cinemeta_meta_cache"].find_one.return_value = {
            "imdb_id": "tt123",
            "media_type": "series",
            "data": {"background": "https://cin/stale.jpg"},
            "expires_at": now - timedelta(hours=1),
            "purge_at": now + timedelta(days=10),
        }
        c_client = AsyncMock()
        c_client.get.return_value = _resp(200, {"meta": {"background": "https://cin/fresh.jpg"}})
        with patch("app.routes.meta.fetchers.get_client", return_value=c_client):
            c_res = await fetchers_mod.fetch_cinemeta_metadata("tt123", "series")
            self.assertEqual(c_res["background"], "https://cin/stale.jpg")
            if fetchers_mod._background_tasks:
                await asyncio.gather(*list(fetchers_mod._background_tasks), return_exceptions=True)

        c_set = self.cols["cinemeta_meta_cache"].update_one.call_args[0][1]["$set"]
        self.assertEqual(c_set["purge_at"] - c_set["expires_at"], timedelta(days=30))
        self.assertEqual(len(fetchers_mod._inflight), 0)


class TestTVDBTranslationPostersAndEpisodes(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tvdb_module._mem_token = "valid-test-token"
        tvdb_module._mem_exp = datetime.now(UTC) + timedelta(days=10)
        tvdb_module._login_blocked_until = None
        tvdb_module._inflight.clear()
        tvdb_module._background_tasks.clear()

        self.cols = {}
        self.db = MagicMock()

        def get_col(name):
            if name not in self.cols:
                c = MagicMock()
                c.find_one.return_value = None
                self.cols[name] = c
            return self.cols[name]

        self.db.get_collection.side_effect = get_col
        self.patches = [
            patch("app.services.db.db", self.db),
            patch("app.services.tvdb.Config.TVDB_API_KEY", "test-tvdb-key"),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        tvdb_module._mem_token = None
        tvdb_module._mem_exp = None
        tvdb_module._inflight.clear()
        tvdb_module._background_tasks.clear()

    async def test_fetch_tvdb_translation_series_and_movie_imdb_resolution(self):
        from app.services.tvdb import fetch_tvdb_translation

        client = AsyncMock()

        async def mock_get(url, headers=None, timeout=None):
            if url.endswith("/v4/series/79481/translations/fra"):
                return _resp(200, {"data": {"name": "Bleach FR", "overview": "Ichigo FR", "language": "fra"}})
            if url.endswith("/v4/search/remoteid/tt11032374"):
                return _resp(200, {"data": [{"movie": {"id": 135714, "name": "Demon Slayer: Mugen Train"}}]})
            if url.endswith("/v4/movies/135714/translations/fra"):
                return _resp(
                    200,
                    {
                        "data": {
                            "name": "Demon Slayer : Le Train de l'Infini",
                            "overview": "Tanjiro et ses compagnons montent a bord du train.",
                            "language": "fra",
                        }
                    },
                )
            return _resp(404)

        client.get.side_effect = mock_get
        with patch("app.services.tvdb.get_client", return_value=client):
            s_tr = await fetch_tvdb_translation("tv", "79481", "fra")
            m_tr = await fetch_tvdb_translation("movie", "tt11032374", "fra")

        self.assertEqual(s_tr["name"], "Bleach FR")
        self.assertEqual(m_tr["name"], "Demon Slayer : Le Train de l'Infini")
        self.assertIn("train", m_tr["overview"])
        called_urls = [c.args[0] for c in client.get.call_args_list]
        self.assertTrue(any(u.endswith("/v4/movies/135714/translations/fra") for u in called_urls))
        self.assertFalse(any("extended" in u for u in called_urls))

    async def test_fetch_tvdb_posters_and_pick_split_cour_vs_multiseason(self):
        from app.services.tvdb import fetch_tvdb_posters, pick_tvdb_poster

        client = AsyncMock()

        async def mock_get(url, headers=None, timeout=None):
            if url.endswith("/v4/series/79481/artworks?type=2"):
                return _resp(
                    200,
                    {
                        "data": {
                            "artworks": [
                                {"type": 2, "image": "https://tvdb/bleach_main_eng.jpg", "language": "eng", "score": 100},
                                {"type": 2, "image": "https://tvdb/bleach_main_fra.jpg", "language": "fra", "score": 80},
                            ]
                        }
                    },
                )
            if url.endswith("/v4/series/79481/artworks?type=7"):
                return _resp(
                    200,
                    {
                        "data": {
                            "artworks": [
                                {"type": 7, "seasonId": 2017, "image": "https://tvdb/bleach_s17_fra.jpg", "language": "fra", "score": 90},
                            ]
                        }
                    },
                )
            if url.endswith("/v4/series/79481/extended?short=true"):
                return _resp(
                    200,
                    {
                        "data": {
                            "image": "https://tvdb/bleach_default.jpg",
                            "seasons": [{"id": 2017, "number": 17, "type": {"id": 1, "type": "official"}}],
                        }
                    },
                )
            return _resp(404)

        client.get.side_effect = mock_get
        with patch("app.services.tvdb.get_client", return_value=client):
            posters = await fetch_tvdb_posters("tv", "79481")

        # Multi-season entry (season_number=None) gets main series poster, NOT S17 poster
        self.assertEqual(pick_tvdb_poster(posters, lang="fra", season_number=None), "https://tvdb/bleach_main_fra.jpg")
        # Single-season split-cour (season_number=17) gets S17 poster
        self.assertEqual(pick_tvdb_poster(posters, lang="fra", season_number=17), "https://tvdb/bleach_s17_fra.jpg")

    async def test_fetch_tvdb_episodes_pagination_and_portuguese_overview_threshold(self):
        from app.services.tvdb import fetch_tvdb_episodes

        client = AsyncMock()

        async def mock_get(url, headers=None, timeout=None):
            # One Piece multi-page + Season 0 special
            if "/series/81797/episodes/default/fra?page=0" in url:
                return _resp(
                    200,
                    {
                        "data": {
                            "episodes": [
                                {"id": 1, "seasonNumber": 0, "number": 1, "absoluteNumber": 0, "name": "Special", "overview": "OAV"},
                                {"id": 2, "seasonNumber": 1, "number": 1, "absoluteNumber": 1, "name": "Je suis Luffy !", "overview": "Ep 1 FR"},
                            ]
                        },
                        "links": {"next": "/v4/series/81797/episodes/default/fra?page=1", "total_items": 3, "page_size": 2},
                    },
                )
            if "/series/81797/episodes/default/fra?page=1" in url:
                return _resp(
                    200,
                    {
                        "data": {
                            "episodes": [
                                {"id": 3, "seasonNumber": 1, "number": 2, "absoluteNumber": 2, "name": "Zoro !", "overview": "Ep 2 FR"},
                            ]
                        },
                        "links": {"next": None},
                    },
                )
            # Portuguese <50% overview-only check: 4 regular eps with 100% English-filled names, only 1/4 (25%) overviews in pt
            if "/series/100/episodes/default/pt?page=0" in url:
                return _resp(
                    200,
                    {
                        "data": {
                            "episodes": [
                                {"id": 90, "seasonNumber": 0, "number": 1, "absoluteNumber": 0, "name": "Special", "overview": "Has overview"},
                                {"id": 101, "seasonNumber": 1, "number": 1, "absoluteNumber": 1, "name": "Ep 1", "overview": "Resumo PT"},
                                {"id": 102, "seasonNumber": 1, "number": 2, "absoluteNumber": 2, "name": "Ep 2", "overview": ""},
                                {"id": 103, "seasonNumber": 1, "number": 3, "absoluteNumber": 3, "name": "Ep 3", "overview": None},
                                {"id": 104, "seasonNumber": 1, "number": 4, "absoluteNumber": 4, "name": "Ep 4", "overview": ""},
                            ]
                        },
                        "links": {},
                    },
                )
            if "/series/100/episodes/default/por?page=0" in url:
                return _resp(
                    200,
                    {
                        "data": {
                            "episodes": [
                                {"id": 101, "seasonNumber": 1, "number": 1, "absoluteNumber": 1, "name": "Ep 1 BR", "overview": "Resumo BR 1"},
                                {"id": 102, "seasonNumber": 1, "number": 2, "absoluteNumber": 2, "name": "Ep 2 BR", "overview": "Resumo BR 2"},
                                {"id": 103, "seasonNumber": 1, "number": 3, "absoluteNumber": 3, "name": "Ep 3 BR", "overview": "Resumo BR 3"},
                                {"id": 104, "seasonNumber": 1, "number": 4, "absoluteNumber": 4, "name": "Ep 4 BR", "overview": "Resumo BR 4"},
                            ]
                        },
                        "links": {},
                    },
                )
            # Series 200 has 3/4 (75%) overviews in pt -> must NOT call por
            if "/series/200/episodes/default/pt?page=0" in url:
                return _resp(
                    200,
                    {
                        "data": {
                            "episodes": [
                                {"id": 201, "seasonNumber": 1, "number": 1, "absoluteNumber": 1, "name": "Ep 1", "overview": "O1"},
                                {"id": 202, "seasonNumber": 1, "number": 2, "absoluteNumber": 2, "name": "Ep 2", "overview": "O2"},
                                {"id": 203, "seasonNumber": 1, "number": 3, "absoluteNumber": 3, "name": "Ep 3", "overview": "O3"},
                                {"id": 204, "seasonNumber": 1, "number": 4, "absoluteNumber": 4, "name": "Ep 4", "overview": ""},
                            ]
                        },
                        "links": {},
                    },
                )
            return _resp(404)

        client.get.side_effect = mock_get
        with patch("app.services.tvdb.get_client", return_value=client):
            op_eps = await fetch_tvdb_episodes("81797", "fra")
            pt_fallback_eps = await fetch_tvdb_episodes("100", "pt")
            pt_sufficient_eps = await fetch_tvdb_episodes("200", "pt")

        self.assertEqual(len(op_eps), 3)
        self.assertEqual([e["name"] for e in op_eps], ["Special", "Je suis Luffy !", "Zoro !"])
        self.assertEqual([e["overview"] for e in pt_fallback_eps], ["Resumo BR 1", "Resumo BR 2", "Resumo BR 3", "Resumo BR 4"])
        self.assertEqual(len(pt_sufficient_eps), 4)
        called_urls = [c.args[0] for c in client.get.call_args_list]
        self.assertTrue(any("/series/100/episodes/default/por" in u for u in called_urls))
        self.assertFalse(any("/series/200/episodes/default/por" in u for u in called_urls))


class TestMetaLocalizationAndBleachRegression(unittest.IsolatedAsyncioTestCase):
    def _bleach_kitsu(self):
        return {
            "data": {
                "id": "244",
                "attributes": {
                    "canonicalTitle": "Bleach",
                    "titles": {"en": "Bleach"},
                    "synopsis": "Ichigo Kurosaki gains Soul Reaper powers.",
                    "subtype": "tv",
                    "episodeCount": 2,
                    "startDate": "2004-10-05",
                    "posterImage": {"original": "https://kitsu/bleach_s1_poster.jpg"},
                    "coverImage": {"original": "https://kitsu/bleach_cover.jpg"},
                },
            },
            "included": [
                {"type": "episodes", "attributes": {"number": 1, "canonicalTitle": "The Day I Became a Shinigami", "airdate": "2004-10-05"}},
                {"type": "episodes", "attributes": {"number": 2, "canonicalTitle": "A Shinigami's Work", "airdate": "2004-10-12"}},
            ],
        }

    def _bleach_anizp(self):
        return {
            "mappings": {"thetvdb_id": 79481, "imdb_id": "tt0434665"},
            "images": [
                {"coverType": "Poster", "url": "https://anizip/bleach_s17_poster_leak.jpg"},
                {"coverType": "Fanart", "url": "https://anizip/bleach_fanart.jpg"},
            ],
            "episodes": {
                "1": {"seasonNumber": 1, "episodeNumber": 1, "absoluteEpisodeNumber": 1, "tvdbId": 297001, "title": {"en": "A Shinigami is Born!", "fr": "Un Shinigami est ne !"}, "overview": "English ep 1"},
                "2": {"seasonNumber": 2, "episodeNumber": 1, "absoluteEpisodeNumber": 21, "tvdbId": 297021, "title": {"en": "Enter! The World of the Shinigami", "fr": "Entrez dans le monde des Shinigami"}, "overview": "English ep 2"},
            },
        }

    def test_bleach_kitsu_244_cover_healthy_vs_anilist_failure(self):
        from app.routes.meta.fetchers import apply_provider_overrides
        from app.routes.meta.stremio import map_kitsu_to_stremio

        user = {"metadata_provider": "anilist", "metadata_language": "eng"}
        kitsu_data = self._bleach_kitsu()
        anizp_data = self._bleach_anizp()

        # 1. AniList fails/times out -> must fall back to kitsu_poster, NEVER Season 17 anizp_poster
        meta_fail = map_kitsu_to_stremio(kitsu_data, "kitsu:244", anizp_data=anizp_data, poster_provider="anilist")
        apply_provider_overrides(meta_fail, user, mal_data=None, al_data=None)
        self.assertEqual(meta_fail["poster"], "https://kitsu/bleach_s1_poster.jpg")
        self.assertNotEqual(meta_fail["poster"], "https://anizip/bleach_s17_poster_leak.jpg")

        # 2. AniList responds -> keeps AniList cover
        meta_ok = map_kitsu_to_stremio(kitsu_data, "kitsu:244", anizp_data=anizp_data, poster_provider="anilist")
        apply_provider_overrides(
            meta_ok,
            user,
            mal_data=None,
            al_data={"coverImage": {"extraLarge": "https://anilist/bleach_cover.jpg"}, "description": "AL desc", "averageScore": 80},
        )
        self.assertEqual(meta_ok["poster"], "https://anilist/bleach_cover.jpg")

    def test_episode_slicing_season0_exclusion_and_french_localization_scenarios(self):
        from app.routes.meta.stremio import _index_tvdb_episodes, map_kitsu_to_stremio

        # Season 0 specials excluded from by_se and by_abs, preserved in by_id
        tvdb_eps = [
            {"id": 9001, "seasonNumber": 0, "number": 1, "absoluteNumber": 1, "name": "Memories in the Rain", "overview": "Special OVA"},
            {"id": 297001, "seasonNumber": 1, "number": 1, "absoluteNumber": 1, "name": "Le jour ou je suis devenu un Shinigami", "overview": "Ichigo rencontre Rukia."},
            {"id": 297021, "seasonNumber": 2, "number": 1, "absoluteNumber": 21, "name": "Entrez ! Le monde des Shinigami", "overview": "Arrivee a la Soul Society."},
            {"id": 990001, "seasonNumber": 17, "number": 14, "absoluteNumber": 380, "name": "Les derniers 9 jours", "overview": "TYBW Part 2 debute."},
        ]
        by_id, by_se, by_abs = _index_tvdb_episodes(tvdb_eps)
        self.assertIn(9001, by_id)
        self.assertNotEqual(by_se[(1, 1)]["id"], 9001)
        self.assertEqual(by_abs[1]["id"], 297001)

        # Scenario 1: Bleach (kitsu:244) multi-season in French with TVDB posters -> main series poster (not S17)
        bleach_posters = {
            "series_posters": [{"image": "https://tvdb/bleach_main_fra.jpg", "language": "fra", "score": 90}],
            "season_posters": [{"seasonNumber": 17, "image": "https://tvdb/bleach_s17_fra.jpg", "language": "fra", "score": 99}],
            "season_images": {},
            "default_image": None,
        }
        m_bleach = map_kitsu_to_stremio(
            self._bleach_kitsu(),
            "kitsu:244",
            anizp_data=self._bleach_anizp(),
            poster_provider="tvdb",
            metadata_language="fra",
            tvdb_translation={"name": "Bleach FR", "overview": "Resume Bleach FR"},
            tvdb_posters=bleach_posters,
            tvdb_episodes=tvdb_eps,
        )
        self.assertEqual(m_bleach["name"], "Bleach FR")
        self.assertEqual(m_bleach["description"], "Resume Bleach FR")
        self.assertEqual(m_bleach["poster"], "https://tvdb/bleach_main_fra.jpg")
        self.assertEqual(m_bleach["videos"][0]["title"], "Le jour ou je suis devenu un Shinigami")
        self.assertEqual(m_bleach["videos"][0]["overview"], "Ichigo rencontre Rukia.")
        self.assertEqual(m_bleach["videos"][1]["title"], "Entrez ! Le monde des Shinigami")

        # Scenario 2: Bleach TYBW Part 2 (kitsu:46903) single-season S17 -> gets S17 poster + sliced ep 1
        tybw_kitsu = {
            "data": {
                "id": "46903",
                "attributes": {"canonicalTitle": "Bleach: Sennen Kessen-hen - Ketsubetsu-tan", "subtype": "tv", "episodeCount": 1, "startDate": "2023-07-08"},
            },
            "included": [{"type": "episodes", "attributes": {"number": 1, "canonicalTitle": "The Last 9 Days", "airdate": "2023-07-08"}}],
        }
        tybw_anizp = {
            "mappings": {"thetvdb_id": 79481},
            "episodes": {"1": {"seasonNumber": 17, "episodeNumber": 14, "absoluteEpisodeNumber": 380, "title": {"en": "The Last 9 Days"}}},
        }
        m_tybw = map_kitsu_to_stremio(
            tybw_kitsu,
            "kitsu:46903",
            anizp_data=tybw_anizp,
            poster_provider="tvdb",
            metadata_language="fra",
            tvdb_translation={"name": "Bleach TYBW P2 FR", "overview": "Guerre sanglante"},
            tvdb_posters=bleach_posters,
            tvdb_episodes=tvdb_eps,
        )
        self.assertEqual(m_tybw["poster"], "https://tvdb/bleach_s17_fra.jpg")
        self.assertEqual(m_tybw["videos"][0]["id"], "kitsu:46903:1")
        self.assertEqual(m_tybw["videos"][0]["title"], "Les derniers 9 jours")
        self.assertEqual(m_tybw["videos"][0]["overview"], "TYBW Part 2 debute.")

        # Scenario 3: One Piece (kitsu:12) keeps Kitsu numbering + TVDB French localization
        op_kitsu = {
            "data": {"id": "12", "attributes": {"canonicalTitle": "One Piece", "subtype": "tv", "episodeCount": 1, "startDate": "1999-10-20"}},
        }
        op_anizp = {
            "mappings": {"thetvdb_id": 81797},
            "episodes": {"1": {"seasonNumber": 1, "episodeNumber": 1, "absoluteEpisodeNumber": 1, "title": {"en": "I'm Luffy!"}}},
        }
        op_tvdb_eps = [{"id": 5001, "seasonNumber": 1, "number": 1, "absoluteNumber": 1, "name": "Je suis Luffy !", "overview": "Luffy prend la mer."}]
        m_op = map_kitsu_to_stremio(
            op_kitsu,
            "kitsu:12",
            anizp_data=op_anizp,
            metadata_language="fra",
            tvdb_episodes=op_tvdb_eps,
        )
        self.assertEqual(len(m_op["videos"]), 1)
        self.assertEqual(m_op["videos"][0]["title"], "Je suis Luffy !")
        self.assertEqual(m_op["videos"][0]["overview"], "Luffy prend la mer.")

        # Scenario 4: Mugen Train Movie (kitsu:42586) localizes meta & videos[0] title + overview
        mugen_kitsu = {
            "data": {
                "id": "42586",
                "attributes": {
                    "canonicalTitle": "Kimetsu no Yaiba Movie: Mugen Ressha-hen",
                    "titles": {"en": "Demon Slayer -Kimetsu no Yaiba- The Movie: Mugen Train"},
                    "synopsis": "English Mugen Train synopsis",
                    "subtype": "movie",
                    "startDate": "2020-10-16",
                },
            }
        }
        m_mugen = map_kitsu_to_stremio(
            mugen_kitsu,
            "kitsu:42586",
            anizp_data={"mappings": {"imdb_id": "tt11032374"}},
            metadata_language="fra",
            tvdb_translation={"name": "Demon Slayer : Le Train de l'Infini", "overview": "Synopsis FR du Train de l'Infini"},
        )
        self.assertEqual(m_mugen["type"], "movie")
        self.assertEqual(m_mugen["name"], "Demon Slayer : Le Train de l'Infini")
        self.assertEqual(m_mugen["description"], "Synopsis FR du Train de l'Infini")
        self.assertEqual(m_mugen["videos"][0]["title"], "Demon Slayer : Le Train de l'Infini")
        self.assertEqual(m_mugen["videos"][0]["overview"], "Synopsis FR du Train de l'Infini")

        # Scenario 5: Untranslated show (Solo Leveling: TVDB name equals AniZip English + empty overview) & missing tvdb_id
        solo_kitsu = {
            "data": {"id": "46231", "attributes": {"canonicalTitle": "Solo Leveling", "subtype": "tv", "episodeCount": 1, "startDate": "2024-01-07"}},
        }
        solo_anizp = {
            "episodes": {
                "1": {
                    "seasonNumber": 1,
                    "episodeNumber": 1,
                    "title": {"en": "I'm Used to It", "fr": "J'en ai l'habitude"},
                    "overview": "English Solo Leveling overview",
                }
            }
        }
        solo_tvdb_eps = [{"id": 7001, "seasonNumber": 1, "number": 1, "absoluteNumber": 1, "name": "I'm Used to It", "overview": ""}]
        m_solo = map_kitsu_to_stremio(
            solo_kitsu,
            "kitsu:46231",
            anizp_data=solo_anizp,
            metadata_language="fra",
            tvdb_episodes=solo_tvdb_eps,
        )
        # TVDB name matched AniZip EN -> prefers AniZip fr title; empty TVDB overview falls back to English
        self.assertEqual(m_solo["videos"][0]["title"], "J'en ai l'habitude")
        self.assertEqual(m_solo["videos"][0]["overview"], "English Solo Leveling overview")

        # Missing tvdb_id -> clean fallback to English without errors
        m_no_tvdb = map_kitsu_to_stremio(solo_kitsu, "kitsu:46231", anizp_data=solo_anizp, metadata_language="fra", tvdb_episodes=[])
        self.assertEqual(m_no_tvdb["videos"][0]["title"], "J'en ai l'habitude")
        self.assertEqual(m_no_tvdb["videos"][0]["overview"], "English Solo Leveling overview")

    async def test_handle_meta_parallel_gather_default_eng_zero_extra_tvdb_and_mugen_sync(self):
        import json
        from app.factory import create_app
        from app.routes.meta.fetchers import resolve_external_ids

        # 1. resolve_external_ids resolves tvdb_id from fribb_mappings in 1 lookup when AniZip misses it
        mock_db = MagicMock()
        mock_db.fribb_mappings.find_one.return_value = {"kitsu_id": 42586, "imdb_id": "tt11032374", "tvdb_id": 348545}
        with patch("app.services.db.get_cached_ids", return_value=None) as mock_gci, patch(
            "app.services.db.db", mock_db
        ), patch("app.services.db.cache_ids") as mock_cache_ids:
            imdb_id, tvdb_id, simkl_id, is_movie = resolve_external_ids("42586", {}, "movie")
        self.assertEqual((imdb_id, tvdb_id, is_movie), ("tt11032374", "348545", True))
        mock_gci.assert_called_once_with("42586")
        mock_db.fribb_mappings.find_one.assert_called_once_with({"kitsu_id": 42586})
        mock_cache_ids.assert_called_once()

        # 2. handle_meta default English user: zero extra TVDB translation/posters/episodes calls + reuses AniList airing payload
        app = create_app()
        eng_user = {
            "uid": "u_eng",
            "manifest_token": "tok_eng",
            "metadata_provider": "anilist",
            "metadata_language": "eng",
            "show_airing_in_synopsis": True,
        }
        kitsu_payload = {
            "data": {
                "id": "244",
                "attributes": {"canonicalTitle": "Bleach", "subtype": "tv", "status": "current", "episodeCount": 1, "startDate": "2004-10-05"},
            }
        }
        al_payload = {
            "status": "RELEASING",
            "description": "AniList synopsis",
            "averageScore": 82,
            "coverImage": {"extraLarge": "https://al/cover.jpg"},
            "nextAiringEpisode": {"episode": 2, "timeUntilAiring": 3600},
        }
        with patch("app.routes.install_access.lookup_user_key", return_value=(eng_user, "token")), patch(
            "app.services.db.get_user_anime_meta_status", return_value=None
        ), patch("app.services.db.get_user_watch_progress", return_value=0), patch(
            "app.services.db.get_cached_ids",
            return_value={"imdb_id": "tt0434665", "tvdb_id": "79481", "simkl_id": "123"},
        ), patch("app.routes.meta.resolve", AsyncMock(return_value=("269", "269"))), patch(
            "app.routes.meta.fetch_kitsu_meta", AsyncMock(return_value=kitsu_payload)
        ), patch(
            "app.routes.meta.fetch_anizp_metadata",
            # ani.zip covers the episodes, so English defaults must not need TVDB (the empty-ani.zip fallback stays off).
            AsyncMock(return_value={"mappings": {"thetvdb_id": 79481, "imdb_id": "tt0434665"}, "episodes": {"1": {"episode": "1"}}}),
        ), patch("app.routes.meta.fetch_cinemeta_metadata", AsyncMock(return_value={})), patch(
            "app.api.anilist.get_public_media", AsyncMock(return_value=al_payload)
        ) as mock_al, patch("app.services.tvdb.fetch_tvdb_translation", AsyncMock()) as mock_tr, patch(
            "app.services.tvdb.fetch_tvdb_posters", AsyncMock()
        ) as mock_po, patch("app.services.tvdb.fetch_tvdb_episodes", AsyncMock()) as mock_ep:
            async with app.test_client() as tc:
                resp = await tc.get("/tok_eng/meta/series/kitsu:244.json")
            self.assertEqual(resp.status_code, 200)
            body = json.loads(await resp.get_data(as_text=True))
            self.assertEqual(body["meta"]["poster"], "https://al/cover.jpg")
            self.assertIn("[Next Airing: Episode 2 releases in 1h]", body["meta"]["description"])
            self.assertEqual(mock_al.call_count, 1)
            mock_tr.assert_not_called()
            mock_po.assert_not_called()
            mock_ep.assert_not_called()

        # 3. handle_meta French Mugen Train: localizes meta + videos[0], preserves localized synopsis over AniList
        fra_user = {"uid": "u_fra", "manifest_token": "tok_fra", "metadata_provider": "anilist", "metadata_language": "fra"}
        mugen_payload = {
            "data": {
                "id": "42586",
                "attributes": {"canonicalTitle": "Mugen Train", "synopsis": "EN", "subtype": "movie", "startDate": "2020-10-16"},
            }
        }
        with patch("app.routes.install_access.lookup_user_key", return_value=(fra_user, "token")), patch(
            "app.services.db.get_user_anime_meta_status", return_value=None
        ), patch("app.services.db.get_user_watch_progress", return_value=0), patch(
            "app.services.db.get_cached_ids",
            return_value={"imdb_id": "tt11032374", "tvdb_id": "348545", "simkl_id": "123"},
        ), patch("app.routes.meta.resolve", AsyncMock(return_value=("40456", "112151"))), patch(
            "app.routes.meta.fetch_kitsu_meta", AsyncMock(return_value=mugen_payload)
        ), patch(
            "app.routes.meta.fetch_anizp_metadata", AsyncMock(return_value={"mappings": {"imdb_id": "tt11032374"}})
        ), patch("app.routes.meta.fetch_cinemeta_metadata", AsyncMock(return_value={})), patch(
            "app.api.anilist.get_public_media", AsyncMock(return_value=al_payload)
        ), patch(
            "app.services.tvdb.fetch_tvdb_translation",
            AsyncMock(return_value={"name": "Demon Slayer : Le Train de l'Infini", "overview": "Resume FR"}),
        ) as mock_mugen_tr:
            async with app.test_client() as tc:
                resp = await tc.get("/tok_fra/meta/movie/kitsu:42586.json")
            self.assertEqual(resp.status_code, 200)
            body = json.loads(await resp.get_data(as_text=True))
            self.assertEqual(body["meta"]["name"], "Demon Slayer : Le Train de l'Infini")
            self.assertEqual(body["meta"]["description"], "Resume FR")
            self.assertEqual(body["meta"]["videos"][0]["title"], "Demon Slayer : Le Train de l'Infini")
            self.assertEqual(body["meta"]["videos"][0]["overview"], "Resume FR")
            self.assertEqual(body["meta"]["imdbRating"], "8.2")
            mock_mugen_tr.assert_awaited_once_with("movies", "tt11032374", "fra", is_releasing=False)


if __name__ == "__main__":
    unittest.main()


