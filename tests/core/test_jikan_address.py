import tests  # noqa: F401  isort: skip

import unittest
from unittest.mock import MagicMock, patch

from app.api import jikan as jikan_api
from app.services import show_details, show_page_catalogs
from config import Config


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


class TestUnconfiguredJikanNoCachePoison(unittest.IsolatedAsyncioTestCase):
    async def test_unconfigured_jikan_does_not_cache_empty_cast_or_person(self):
        with (
            patch.object(jikan_api, "get_jikan_endpoints", return_value=[]),
            patch.object(show_details, "_read_cache", return_value=None),
            patch.object(show_details, "_write_cache") as write_mock,
        ):
            cast = await show_details.get_mal_cast("12345")
        self.assertEqual(cast, [])
        write_mock.assert_not_called()

        with patch.object(jikan_api, "get_jikan_endpoints", return_value=[]):
            items, deferred, failed = await show_page_catalogs._fetch_mal_person_raw(999)
        self.assertEqual((items, deferred, failed), ([], False, True))
