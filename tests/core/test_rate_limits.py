import tests  # noqa: F401  isort: skip

import time
import unittest
from unittest.mock import patch

from app.routes import utils
from run import app


class TestRateLimitRule(unittest.IsolatedAsyncioTestCase):

    async def test_rate_limit_uses_route_rule(self):
        """Test rate limiting groups by url_rule rather than raw request.path."""
        tc = app.test_client()

        # Catalog endpoints are rate limited to 120 req/min
        from app.routes.utils import _rate_limit_buckets
        _rate_limit_buckets.clear()

        # Mock respond_with
        with patch("app.routes.catalog.is_valid_user_id", return_value=True), \
             patch("app.routes.install_access.lookup_user_key", return_value=({"uid": "test_user"}, "token")):
            # Send requests to different paths matching the same rule
            await tc.get("/token1/catalog/anime/top.json")
            await tc.get("/token2/catalog/anime/top.json")

            # Check that _rate_limit_buckets has an entry keyed by rule, not literal path
            rules_used = [k[1] for k in _rate_limit_buckets.keys()]
            self.assertTrue(
                any("/<user_id>/catalog/<string:catalog_type>/<string:catalog_id>.json" in r for r in rules_used),
                f"Expected route rule in keys, got {rules_used}"
            )
            # Ensure literal paths weren't used as keys
            self.assertNotIn("/token1/catalog/anime/top.json", rules_used)
            self.assertNotIn("/token2/catalog/anime/top.json", rules_used)


class TestRateLimitKey(unittest.IsolatedAsyncioTestCase):
    async def test_ids_share_bucket_but_users_do_not(self):
        from app.routes import utils
        from run import app

        utils._rate_limit_buckets.clear()
        tc = app.test_client()
        for i in range(1, 62):
            r = await tc.get(f"/rl_user_aaa/subtitles/series/kitsu:{i}:1.json")
        self.assertEqual(r.status_code, 429, "61st subtitle request for one user across different IDs should be limited")
        r = await tc.get("/rl_user_bbb/subtitles/series/kitsu:1:1.json")
        self.assertEqual(r.status_code, 200, "another user on the same IP keeps their own limit")
        utils._rate_limit_buckets.clear()


class TestSignedInMetaLimit(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        utils._rate_limit_buckets.clear()

    def tearDown(self):
        utils._rate_limit_buckets.clear()

    async def _fill(self, client, user: str, count: int):
        await client.get(f"/{user}/meta/series/kitsu:1.json")
        (key,) = [k for k in utils._rate_limit_buckets if k[2] == user and "/meta/" in k[1]]
        utils._rate_limit_buckets[key] = [time.monotonic()] * count

    async def test_nuvio_badge_burst_is_not_blocked(self):
        # Nuvio's badge check for ~300 series in a minute stays under the limit.
        client = app.test_client()
        await self._fill(client, "someuser", 300)
        resp = await client.get("/someuser/meta/series/kitsu:1.json")
        self.assertNotEqual(resp.status_code, 429)

    async def test_limit_still_applies(self):
        client = app.test_client()
        await self._fill(client, "someuser", 600)
        resp = await client.get("/someuser/meta/series/kitsu:1.json")
        self.assertEqual(resp.status_code, 429)
