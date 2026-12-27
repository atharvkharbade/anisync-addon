import tests  # noqa: F401  isort: skip

import unittest
from unittest.mock import AsyncMock, patch

import httpx

from app.api import simkl
from app.lib.id_resolver import resolvers
from config import Config


class TestSimklTransport(unittest.IsolatedAsyncioTestCase):
    async def test_identification_and_payloads(self):
        requests = []

        def send(request):
            requests.append(request)
            return httpx.Response(200, json={"access_token": "v1", "anime": []})

        client = httpx.AsyncClient(transport=httpx.MockTransport(send))
        self.addAsyncCleanup(client.aclose)
        with (
            patch.object(simkl, "get_client", return_value=client),
            patch.object(Config, "SIMKL_CLIENT_ID", "legacy-client"),
            patch.object(Config, "APP_VERSION", "1.6.0"),
        ):
            self.assertEqual(await simkl.get_access_token("code"), "v1")
            await simkl.get_user_details("v1")
            await simkl.get_user_anime_list("v1", "watching")
            await simkl.sync_history("v1", "1", None, None, 2, "show")
            await simkl.add_to_list("v1", {"simkl": 1})
            await simkl.get_anime("1")

        self.assertEqual(
            [request.url.path for request in requests],
            [
                "/oauth/token",
                "/users/settings",
                "/sync/all-items/anime/watching",
                "/sync/history",
                "/sync/add-to-list",
                "/anime/1",
            ],
        )
        for request in requests:
            self.assertEqual(request.url.params["client_id"], "legacy-client")
            self.assertEqual(request.url.params["app-name"], "anisync")
            self.assertEqual(request.url.params["app-version"], "1.6.0")
            self.assertEqual(request.headers["User-Agent"], "AniSync/1.6.0")
        self.assertEqual(requests[2].url.params["extended"], "full")
        self.assertEqual(requests[0].headers["Content-Type"], "application/json")
        self.assertEqual(requests[1].headers["Authorization"], "Bearer v1")
        self.assertEqual(requests[1].headers["simkl-api-key"], "legacy-client")
        self.assertNotIn("authorization", requests[-1].headers)
        self.assertEqual(requests[-1].extensions["timeout"]["read"], 8)

    async def test_resolver_uses_identified_public_lookup_and_preserves_misses(self):
        requests = []

        async def send(url, **kwargs):
            requests.append((url, kwargs))
            return httpx.Response(404, text="not JSON")

        with (
            patch.object(resolvers, "db"),
            patch.object(resolvers, "get_cached_ids_by_simkl", return_value=None),
            patch.object(resolvers, "is_fallback_miss", side_effect=[True, False]),
            patch.object(resolvers, "record_fallback_miss") as record,
            patch.object(simkl, "get_client") as get_client,
        ):
            resolvers.db.fribb_mappings.find_one.return_value = None
            resolvers.db.user_watchlist_cache.find_one.return_value = None
            get_client.return_value.get = AsyncMock(side_effect=send)
            self.assertIsNone(await resolvers.resolve_simkl_to_kitsu("81"))
            self.assertIsNone(await resolvers.resolve_simkl_to_kitsu("81"))
        record.assert_not_called()
        [(url, options)] = requests
        self.assertTrue(url.endswith("/anime/81"))
        self.assertEqual(options["params"]["app-name"], "anisync")
        self.assertEqual(options["timeout"], 8)
