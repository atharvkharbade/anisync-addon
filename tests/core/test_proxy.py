import tests  # noqa: F401  isort: skip

import asyncio
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from app.services import http as http_service
from app.services import http as http_svc
from config import Config

PROXY = "http://user:secret@proxy.example:8080"


class _FakeProxy:
    def __init__(self, error=None):
        self.error = error
        self.calls = 0

    async def handle_async_request(self, request):
        self.calls += 1
        if self.error:
            raise self.error
        return httpx.Response(200, text="via-proxy")

    async def aclose(self):
        pass


class TestProxyFallbackTransport(unittest.TestCase):
    def setUp(self):
        http_svc._proxy_down_until.clear()
        self.seen = []

        def direct(request):
            self.seen.append((request.method, str(request.url), request.content))
            return httpx.Response(200, text="direct")

        self.transport = http_svc.ProxyFallbackTransport(
            PROXY, proxy_limits=httpx.Limits(), direct_limits=httpx.Limits(),
        )
        self.transport._direct = httpx.MockTransport(direct)

    def tearDown(self):
        http_svc._proxy_down_until.clear()

    def _send(self, method="GET", url="https://graphql.anilist.co", **kwargs):
        async def run():
            async with httpx.AsyncClient(transport=self.transport) as client:
                return await client.request(method, url, **kwargs)
        return asyncio.run(run())

    def test_working_proxy_is_used(self):
        self.transport._proxy = _FakeProxy()
        self.assertEqual(self._send().text, "via-proxy")
        self.assertEqual(self.seen, [])

    def test_dead_proxy_falls_back_and_is_skipped_during_cooldown(self):
        proxy = _FakeProxy(httpx.ProxyError("CONNECT refused"))
        self.transport._proxy = proxy
        with self.assertLogs("anisync.http", level="WARNING") as logs:
            self.assertEqual(self._send().text, "direct")
        self.assertIn("AniList", logs.output[0])
        self.assertNotIn("secret", "".join(logs.output))
        self.assertEqual(self._send().text, "direct")
        self.assertEqual(proxy.calls, 1)

    def test_proxy_is_tried_again_after_cooldown(self):
        proxy = _FakeProxy(httpx.ConnectError("refused"))
        self.transport._proxy = proxy
        with self.assertLogs("anisync.http", level="WARNING"):
            self._send()
        http_svc._proxy_down_until[PROXY] = 0.0
        proxy.error = None
        self.assertEqual(self._send().text, "via-proxy")
        self.assertEqual(proxy.calls, 2)

    def test_signin_token_post_is_resent_with_same_body(self):
        self.transport._proxy = _FakeProxy(httpx.ConnectTimeout("slow proxy"))
        with self.assertLogs("anisync.http", level="WARNING"):
            response = self._send("POST", "https://myanimelist.net/v1/oauth2/token", data={"code": "abc", "grant_type": "authorization_code"})
        self.assertEqual(response.text, "direct")
        self.assertEqual(self.seen[0][0], "POST")
        self.assertIn(b"code=abc", self.seen[0][2])

    def test_failure_after_request_was_sent_is_not_resent(self):
        self.transport._proxy = _FakeProxy(httpx.ReadTimeout("no reply"))
        with self.assertRaises(httpx.ReadTimeout):
            self._send("POST", "https://myanimelist.net/v1/oauth2/token", data={"code": "abc"})
        self.assertEqual(self.seen, [])
        self.assertEqual(http_svc._proxy_down_until, {})

    def test_fallback_can_be_turned_off(self):
        self.transport._proxy = _FakeProxy(httpx.ProxyError("down"))
        with patch.object(Config, "PROXY_DIRECT_FALLBACK", False):
            with self.assertRaises(httpx.ProxyError):
                self._send()
        self.assertEqual(self.seen, [])

    def test_streamed_body_is_not_resent(self):
        self.transport._proxy = _FakeProxy(httpx.ProxyError("down"))

        async def body():
            yield b"chunk"

        with self.assertRaises(httpx.ProxyError):
            self._send("POST", "https://api.simkl.com/sync/history", content=body())
        self.assertEqual(self.seen, [])


class TestProxyMountsUseFallback(unittest.TestCase):
    def tearDown(self):
        http_svc._client = None

    def test_service_and_global_proxies_get_fallback_transport(self):
        http_svc._client = None
        with patch.object(Config, "PROXY_URL", PROXY), patch.object(Config, "PROXY_ANILIST", PROXY), \
                patch.object(Config, "PROXY_MAL", "direct"):
            client = http_svc.get_client()
        mounts = {getattr(p, "pattern", str(p)): t for p, t in client._mounts.items()}
        self.assertIsInstance(mounts["all://graphql.anilist.co"], http_svc.ProxyFallbackTransport)
        self.assertIsInstance(mounts["all://"], http_svc.ProxyFallbackTransport)
        self.assertNotIsInstance(mounts["all://api.myanimelist.net"], http_svc.ProxyFallbackTransport)
        self.assertIsNotNone(mounts["all://graphql.anilist.co"]._pool._proxy_url)


def _is_proxy_transport(transport) -> bool:
    pool = getattr(transport, "_pool", None)
    return pool is not None and getattr(pool, "_proxy_url", None) is not None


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
