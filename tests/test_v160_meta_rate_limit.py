import tests  # noqa: F401  isort: skip

import time
import unittest

from run import app
from app.routes import utils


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


if __name__ == "__main__":
    unittest.main()
