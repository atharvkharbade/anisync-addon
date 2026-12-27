import tests  # noqa: F401  isort: skip

import datetime
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import mongomock

from app.api import jikan as jikan_api
from app.lib import meta_providers
from app.services import http as http_svc
from app.services import tmdb_images
from config import Config


def _is_proxy_transport(transport) -> bool:
    pool = getattr(transport, "_pool", None)
    return pool is not None and getattr(pool, "_proxy_url", None) is not None


class TestJikanEnvConfiguration(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        jikan_api._warned_bad_urls.clear()
        jikan_api._warned_unconfigured = False
        jikan_api._unreachable_until.clear()

    def test_order_and_deduplication(self):
        with (
            patch.object(Config, "CUSTOM_JIKAN_URL", "https://custom.jikan.test/v4/"),
            patch.object(Config, "JIKAN_PUBLIC_URLS", "https://m1.test/v4, https://custom.jikan.test/v4, https://m2.test/v1/"),
        ):
            self.assertEqual(
                jikan_api.get_jikan_endpoints(),
                ["https://custom.jikan.test/v4", "https://m1.test/v4", "https://m2.test/v1"],
            )

    def test_invalid_urls_warn_and_are_skipped(self):
        with (
            patch.object(Config, "CUSTOM_JIKAN_URL", "not-a-url"),
            patch.object(Config, "JIKAN_PUBLIC_URLS", "ftp://wrong.scheme/v4, https://good.test/v4"),
            self.assertLogs("anisync.catalog", level="WARNING") as logs,
        ):
            eps = jikan_api.get_jikan_endpoints()
        self.assertEqual(eps, ["https://good.test/v4"])
        joined = "\n".join(logs.output)
        self.assertIn("CUSTOM_JIKAN_URL", joined)
        self.assertIn("JIKAN_PUBLIC_URLS", joined)

    async def test_empty_config_warns_once_and_returns_none_even_with_raise_on_error(self):
        fake_client = MagicMock()
        with (
            patch.object(Config, "CUSTOM_JIKAN_URL", ""),
            patch.object(Config, "JIKAN_PUBLIC_URLS", ()),
            patch.object(jikan_api, "get_client", return_value=fake_client),
        ):
            with self.assertLogs("anisync.catalog", level="WARNING") as logs:
                self.assertTrue(jikan_api.warn_if_jikan_unconfigured())
            self.assertIn("Jikan is not configured", "\n".join(logs.output))
            # Calling again doesn't spam a duplicate warning
            self.assertTrue(jikan_api.warn_if_jikan_unconfigured())
            self.assertIsNone(await jikan_api._jikan_request("/people/1/full", raise_on_error=True))
            self.assertIsNone(await jikan_api.get_person_full(1, raise_on_error=True))
            self.assertIsNone(await jikan_api.get_anime_characters(1, raise_on_error=True))
            fake_client.get.assert_not_called()


class TestProxyRoutingAndServiceNames(unittest.TestCase):
    def tearDown(self):
        http_svc._client = None

    def _init_mounts(self, **config_overrides):
        http_svc._client = None
        defaults = {
            "PROXY_URL": "",
            "PROXY_ANILIST": "",
            "PROXY_MAL": "",
            "PROXY_SIMKL": "",
            "PROXY_JIKAN": "",
            "PROXY_JIKAN_CUSTOM": "",
            "PROXY_KITSU": "",
            "PROXY_ANIZP": "",
            "PROXY_CINEMETA": "",
            "PROXY_ARM": "",
            "PROXY_GITHUB": "",
            "PROXY_METAHUB": "",
            "PROXY_RPDB": "",
            "PROXY_FANART": "",
            "PROXY_TVDB": "",
            "PROXY_TMDB": "",
            "PROXY_MALSYNC": "",
            "PROXY_STREMIO": "",
            "PROXY_NUVIO": "",
            "CUSTOM_JIKAN_URL": "",
            "JIKAN_PUBLIC_URLS": (),
            "NUVIO_BASE_URL": "https://api.nuvio.tv",
        }
        defaults.update(config_overrides)
        patches = [patch.object(Config, k, v) for k, v in defaults.items()]
        for p in patches:
            p.start()
        try:
            client = http_svc.init_client() or http_svc.get_client()
            mounts = {getattr(pattern, "pattern", str(pattern)): transport for pattern, transport in client._mounts.items()}
            return mounts, client
        finally:
            for p in reversed(patches):
                p.stop()
            http_svc._client = None

    def test_new_service_proxies_and_direct_overrides(self):
        mounts, client = self._init_mounts(
            PROXY_URL="http://global.proxy:8080",
            PROXY_TMDB="http://tmdb.proxy:8080",
            PROXY_MALSYNC="direct",
            PROXY_STREMIO="http://stremio.proxy:8080",
            PROXY_NUVIO="http://nuvio.proxy:8080",
            NUVIO_BASE_URL="https://custom.nuvio.example",
        )
        self.assertTrue(_is_proxy_transport(mounts["all://api.themoviedb.org"]))
        self.assertTrue(_is_proxy_transport(mounts["all://api.tmdb.org"]))
        self.assertFalse(_is_proxy_transport(mounts["all://api.malsync.moe"]))
        self.assertTrue(_is_proxy_transport(mounts["all://api.strem.io"]))
        self.assertTrue(_is_proxy_transport(mounts["all://custom.nuvio.example"]))
        # Image host stays outside api.themoviedb.org override (falls under all:// or direct when no global proxy)
        self.assertNotIn("all://image.tmdb.org", mounts)

        # Empty per-service proxy + empty PROXY_URL -> direct
        mounts_direct, client_direct = self._init_mounts(PROXY_URL="")
        self.assertNotIn("all://api.themoviedb.org", mounts_direct)
        self.assertFalse(_is_proxy_transport(client_direct._transport_for_url(httpx.URL("https://api.themoviedb.org/3/tv/1"))))

    def test_jikan_public_vs_custom_direct_even_with_global_proxy_and_overlap(self):
        mounts, client = self._init_mounts(
            PROXY_URL="http://global.proxy:8080",
            PROXY_JIKAN="http://jikan.proxy:8080",
            CUSTOM_JIKAN_URL="https://selfhost.example/v4",
            JIKAN_PUBLIC_URLS=("https://selfhost.example/v4", "https://mirror.example/v4", "https://tenrai.example/v1"),
        )
        self.assertFalse(_is_proxy_transport(mounts["all://selfhost.example"]))
        self.assertFalse(_is_proxy_transport(client._transport_for_url(httpx.URL("https://selfhost.example/v4/anime/1"))))
        self.assertTrue(_is_proxy_transport(mounts["all://mirror.example"]))
        self.assertTrue(_is_proxy_transport(mounts["all://tenrai.example"]))

        # PROXY_JIKAN_CUSTOM proxies the self-hosted Jikan host when set
        mounts_custom_proxy, _ = self._init_mounts(
            CUSTOM_JIKAN_URL="https://selfhost.example/v4",
            PROXY_JIKAN_CUSTOM="http://custom.jikan.proxy:8080",
        )
        self.assertTrue(_is_proxy_transport(mounts_custom_proxy["all://selfhost.example"]))

    def test_service_names_for_logs(self):
        with (
            patch.object(Config, "CUSTOM_JIKAN_URL", "https://selfhost.example/v4"),
            patch.object(Config, "JIKAN_PUBLIC_URLS", ("https://other.mirror.test/v4",)),
            patch.object(Config, "NUVIO_BASE_URL", "https://nuvio.custom.test"),
        ):
            self.assertEqual(http_svc._service_name("api.themoviedb.org"), "TMDB")
            self.assertEqual(http_svc._service_name("api.tmdb.org"), "TMDB")
            with patch.object(Config, "TMDB_API_BASE", "https://tmdb.example.workers.dev/3"):
                self.assertEqual(http_svc._service_name("tmdb.example.workers.dev"), "TMDB")
            self.assertEqual(http_svc._service_name("api.malsync.moe"), "MALSync")
            self.assertEqual(http_svc._service_name("api.strem.io"), "Stremio")
            self.assertEqual(http_svc._service_name("api.nuvio.tv"), "Nuvio")
            self.assertEqual(http_svc._service_name("nuvio.custom.test"), "Nuvio")
            self.assertEqual(http_svc._service_name("api.jikan.moe"), "Jikan")
            self.assertEqual(http_svc._service_name("jikanfortheweebs.midnightignite.me"), "Jikan (mirror)")
            self.assertEqual(http_svc._service_name("api.tenrai.org"), "Jikan (Tenrai)")
            self.assertEqual(http_svc._service_name("selfhost.example"), "Jikan (self-hosted)")
            self.assertEqual(http_svc._service_name("other.mirror.test"), "Jikan (mirror)")


class TestSequelTmdbBackdrops(unittest.TestCase):
    def test_ranking_filters_small_and_prefers_textless(self):
        urls = tmdb_images.rank_tmdb_backdrops([
            {"path": "/small.jpg", "width": 780, "lang": None, "votes": 10.0},
            {"path": "/en_high.jpg", "width": 1920, "lang": "en", "votes": 9.5},
            {"path": "/textless_low.jpg", "width": 1280, "lang": None, "votes": 7.0},
            {"path": "/textless_xx.jpg", "width": 1920, "lang": "xx", "votes": 8.5},
        ])
        self.assertEqual(
            urls,
            [
                "https://image.tmdb.org/t/p/w1280/textless_xx.jpg",
                "https://image.tmdb.org/t/p/w1280/textless_low.jpg",
                "https://image.tmdb.org/t/p/w1280/en_high.jpg",
            ],
        )

    def test_sequel_cache_hit_skips_disallow_and_spreads_seasons_over_3_backdrops(self):
        client = mongomock.MongoClient()
        db = client["anisync_test"]
        now = datetime.datetime.now(datetime.UTC)
        db.fribb_mappings.insert_many([
            {"kitsu_id": 102, "mal_id": 202, "anilist_id": 302, "tvdb_id": 50, "tvdb_season": 2, "tmdb_tv_id": 900},
            {"kitsu_id": 104, "mal_id": 204, "anilist_id": 304, "tvdb_id": 50, "tvdb_season": 4, "tmdb_tv_id": 900},
            {"kitsu_id": 105, "mal_id": 205, "anilist_id": 305, "tvdb_id": 50, "tvdb_season": 5, "tmdb_tv_id": 900},
        ])
        # Cached AniZip episode-1 still should NOT be picked because TMDB cache hits
        db.anizp_meta_cache.insert_one({"key": "al_302", "data": {"episodes": {"1": {"image": "https://img/ep1_blurry.jpg"}}}})
        db.tmdb_images_cache.insert_one({
            "_id": "tv:900",
            "backdrops": [
                {"path": "/s1_poster_dup.jpg", "width": 1920, "lang": None, "votes": 10.0},
                {"path": "/b1.jpg", "width": 1920, "lang": None, "votes": 9.0},
                {"path": "/b2.jpg", "width": 1920, "lang": None, "votes": 8.0},
                {"path": "/b3.jpg", "width": 1920, "lang": None, "votes": 7.0},
            ],
            "expires_at": now + datetime.timedelta(days=10),
        })
        disallow_s1 = "https://image.tmdb.org/t/p/w1280/s1_poster_dup.jpg"
        metas = [
            {"id": "kitsu:102", "kitsu_id": "102", "mal_id": "202", "anilist_id": "302", "type": "series", "poster": disallow_s1},
            {"id": "kitsu:104", "kitsu_id": "104", "mal_id": "204", "anilist_id": "304", "type": "series", "poster": disallow_s1},
            {"id": "kitsu:105", "kitsu_id": "105", "mal_id": "205", "anilist_id": "305", "type": "series", "poster": disallow_s1},
        ]
        scheduled = []
        with (
            patch("app.services.db.db", db),
            patch.object(Config, "FANART_API_KEY", ""),
            patch.object(tmdb_images, "db", db),
            patch.object(tmdb_images, "has_credentials", return_value=True),
            patch.object(tmdb_images, "bg_warm_tmdb_images", AsyncMock()) as tmdb_warm,
            patch.object(meta_providers, "_schedule_bg", side_effect=lambda fn: scheduled.append(fn)),
        ):
            overrides = meta_providers.enrich_catalog_metas_artwork(metas, {"meta_backdrop_provider": "cinemeta"}, landscape=True)
            for fn in scheduled:
                if callable(fn):
                    fn().close()

        # unused = [b1, b2, b3]; s2 -> (2-1)%3=1 -> b2, s4 -> (4-1)%3=0 -> b1, s5 -> (5-1)%3=1 -> b2
        self.assertEqual(overrides[0], "https://image.tmdb.org/t/p/w1280/b2.jpg")
        self.assertEqual(overrides[1], "https://image.tmdb.org/t/p/w1280/b1.jpg")
        self.assertEqual(overrides[2], "https://image.tmdb.org/t/p/w1280/b2.jpg")
        self.assertNotIn(disallow_s1, overrides.values())
        tmdb_warm.assert_not_called()

    def test_cache_miss_uses_episode_still_and_schedules_callable_warm_and_respects_no_creds(self):
        client = mongomock.MongoClient()
        db = client["anisync_test"]
        db.fribb_mappings.insert_one({"kitsu_id": 102, "mal_id": 202, "anilist_id": 302, "tvdb_id": 50, "tvdb_season": 2, "tmdb_tv_id": 901})
        db.anizp_meta_cache.insert_many([
            {"key": "al_302", "data": {"episodes": {"1": {"image": "https://img/ep1_still.jpg"}}}},
            {"key": "mal_202", "data": {"episodes": {"1": {"image": "https://img/ep1_still.jpg"}}}},
        ])
        metas = [{"id": "kitsu:102", "kitsu_id": "102", "mal_id": "202", "anilist_id": "302", "type": "series", "poster": "https://img/p.jpg"}]
        scheduled = []

        with (
            patch("app.services.db.db", db),
            patch.object(Config, "FANART_API_KEY", ""),
            patch.object(tmdb_images, "db", db),
            patch.object(tmdb_images, "has_credentials", return_value=True),
            patch.object(tmdb_images, "bg_warm_tmdb_images", MagicMock()) as tmdb_warm,
            patch.object(meta_providers, "_schedule_bg", side_effect=lambda fn: scheduled.append(fn)),
        ):
            overrides = meta_providers.enrich_catalog_metas_artwork(metas, {"meta_backdrop_provider": "cinemeta"}, landscape=True)

        self.assertEqual(overrides[0], "https://img/ep1_still.jpg")
        self.assertEqual(len(scheduled), 1)
        self.assertTrue(callable(scheduled[0]))
        scheduled[0]()
        tmdb_warm.assert_called_once_with(["901"])

        # No credentials: even if cache wasn't hit or present, no warm scheduled and episode-1 still returned
        scheduled.clear()
        with (
            patch("app.services.db.db", db),
            patch.object(Config, "FANART_API_KEY", ""),
            patch.object(tmdb_images, "db", db),
            patch.object(tmdb_images, "has_credentials", return_value=False),
            patch.object(meta_providers, "_schedule_bg", side_effect=lambda fn: scheduled.append(fn)),
        ):
            overrides_no_creds = meta_providers.enrich_catalog_metas_artwork(metas, {"meta_backdrop_provider": "cinemeta"}, landscape=True)
        self.assertEqual(overrides_no_creds[0], "https://img/ep1_still.jpg")
        self.assertEqual(scheduled, [])


if __name__ == "__main__":
    unittest.main()
