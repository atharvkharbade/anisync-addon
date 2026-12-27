import tests  # noqa: F401  isort: skip

import asyncio
import unittest
from unittest.mock import patch

import httpx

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


if __name__ == "__main__":
    unittest.main()
