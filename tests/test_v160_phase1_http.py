import tests  # noqa: F401  isort: skip

import logging
import unittest
from unittest.mock import patch

import httpx

from app.services.http import PersistentAsyncClient
from config import Config


class TestOutboundLogs(unittest.IsolatedAsyncioTestCase):
    async def test_outbound_modes_and_image_exception(self):
        cases = [
            ("off", "graphql.anilist.co", 400, None),
            ("off", "graphql.anilist.co", 500, logging.WARNING),
            ("slow", "graphql.anilist.co", 200, None),
            ("slow", "graphql.anilist.co", 429, logging.WARNING),
            ("all", "graphql.anilist.co", 200, logging.INFO),
            ("all", "media.kitsu.app", 200, None),
            ("all", "media.kitsu.app", 404, logging.INFO),
        ]
        for mode, host, status, level in cases:
            with self.subTest(mode=mode, host=host, status=status):
                transport = httpx.MockTransport(lambda request, status=status: httpx.Response(status))
                client = PersistentAsyncClient(transport=transport)
                capture = self.assertLogs("anisync.http") if level is not None else self.assertNoLogs("anisync.http")
                try:
                    with patch.multiple(Config, LOG_HTTP_CALLS=mode, LOG_SLOW_MS=60000), capture as logs:
                        response = await client.get(f"https://{host}/secret-path?api_key=secret-query")
                    self.assertEqual(response.status_code, status)
                    if level is not None:
                        self.assertEqual(logs.records[0].levelno, level)
                        self.assertNotIn("secret", logs.output[0])
                finally:
                    await client._real_close()

    async def test_connect_error_in_off_mode_has_no_traceback_or_url(self):
        def fail(request):
            raise httpx.ConnectError(str(request.url), request=request)

        client = PersistentAsyncClient(transport=httpx.MockTransport(fail))
        try:
            with patch.object(Config, "LOG_HTTP_CALLS", "off"), self.assertLogs("anisync.http") as logs:
                with self.assertRaises(httpx.ConnectError):
                    await client.get("https://api.ratingposterdb.com/secret/isValid")
            self.assertIn("RPDB GET → ConnectError", logs.output[0])
            self.assertNotIn("secret", logs.output[0])
            self.assertIsNone(logs.records[0].exc_info)
        finally:
            await client._real_close()
