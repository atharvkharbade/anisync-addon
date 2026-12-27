"""Loads first, so a run without "-t ." gets the test settings too."""

import tests  # noqa: F401  isort: skip

import unittest

import httpx

from config import Config


class TestOwnDatabase(unittest.IsolatedAsyncioTestCase):
    def test_never_uses_the_real_database_or_keys(self):
        self.assertTrue(Config.MONGO_DB.startswith("anisync_test"))
        self.assertEqual(Config.SECRET_KEY, "only-for-tests")
        self.assertFalse(Config.KITSU_PASSWORD)

    async def test_never_uses_the_internet(self):
        async with httpx.AsyncClient() as client:
            with self.assertRaises(httpx.ConnectError):
                await client.get("https://example.com")
