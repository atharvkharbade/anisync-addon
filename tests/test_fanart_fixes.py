"""Regression tests for the Fanart.tv provider (app/services/fanart.py, catalog enrichment)."""

import tests  # noqa: F401  isort: skip

import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from app.services.fanart import fetch_fanart


def _resp(status, data=None):
    r = MagicMock(status_code=status)
    r.json.return_value = data if data is not None else {}
    return r


ART = {"showbackground": [{"url": "https://assets.fanart.tv/fanart/x.jpg", "lang": "", "likes": "3"}]}


class TestFetchFanart(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.col = MagicMock()
        self.col.find_one.return_value = None
        db = MagicMock()
        db.get_collection.return_value = self.col
        self.patches = [
            patch("app.services.db.db", db),
            patch("app.services.fanart.Config.FANART_API_KEY", "server-key"),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    async def test_invalid_personal_key_falls_back_to_project_key(self):
        client = AsyncMock()
        client.get.side_effect = [_resp(401), _resp(200, ART)]
        with patch("app.services.fanart.get_client", return_value=client):
            data = await fetch_fanart("tv", "267440", client_key="bad-personal-key")
        self.assertEqual(data, ART)
        first, second = client.get.call_args_list
        self.assertEqual(first.kwargs["headers"], {"api-key": "server-key", "client-key": "bad-personal-key"})
        self.assertEqual(second.kwargs["headers"], {"api-key": "server-key"})
        # Keys only ever travel in headers, never in the URL
        for call in client.get.call_args_list:
            self.assertNotIn("key", call.args[0])

    async def test_no_retry_without_personal_key(self):
        client = AsyncMock()
        client.get.return_value = _resp(401)
        with patch("app.services.fanart.get_client", return_value=client):
            data = await fetch_fanart("tv", "267440")
        self.assertEqual(data, {})
        self.assertEqual(client.get.call_count, 1)

    async def test_personal_key_precedence_over_env_key(self):
        client = AsyncMock()
        client.get.return_value = _resp(200, ART)
        user_key = "0123456789abcdef0123456789abcdef"
        with patch("app.services.fanart.get_client", return_value=client):
            data = await fetch_fanart("tv", "267440", client_key=user_key)
        self.assertEqual(data, ART)
        self.assertEqual(client.get.call_count, 1)
        call_headers = client.get.call_args.kwargs["headers"]
        self.assertEqual(call_headers.get("api-key"), "server-key")
        self.assertEqual(call_headers.get("client-key"), user_key)

    async def test_env_key_used_when_no_personal_key(self):
        client = AsyncMock()
        client.get.return_value = _resp(200, ART)
        with patch("app.services.fanart.get_client", return_value=client):
            data = await fetch_fanart("tv", "267440", client_key=None)
        self.assertEqual(data, ART)
        self.assertEqual(client.get.call_count, 1)
        call_headers = client.get.call_args.kwargs["headers"]
        self.assertEqual(call_headers.get("api-key"), "server-key")
        self.assertNotIn("client-key", call_headers)

    async def test_no_keys_returns_empty_without_network_call(self):
        client = AsyncMock()
        with patch("app.services.fanart.Config.FANART_API_KEY", ""):
            with patch("app.services.fanart.get_client", return_value=client):
                data = await fetch_fanart("tv", "267440", client_key="")
        self.assertEqual(data, {})
        client.get.assert_not_called()

    async def test_validator_personal_key_paths(self):
        from app.routes.ui.validation import check_fanart_api_key_valid

        client = AsyncMock()
        # Direct project key success
        client.get.return_value = _resp(200)
        with patch("app.services.http.get_client", return_value=client):
            valid, msg = await check_fanart_api_key_valid("test-key")
            self.assertTrue(valid)
            self.assertIn("verified", msg)

        # 401 on project key, 200 on client-key with server key
        client.get.side_effect = [_resp(401), _resp(200)]
        with patch("app.services.http.get_client", return_value=client), patch(
            "config.Config.FANART_API_KEY", "server-key"
        ):
            valid, msg = await check_fanart_api_key_valid("client-vip-key")
            self.assertTrue(valid)
            self.assertIn("verified", msg)

        # Invalid on both
        client.get.side_effect = [_resp(401), _resp(401)]
        with patch("app.services.http.get_client", return_value=client), patch(
            "config.Config.FANART_API_KEY", "server-key"
        ):
            valid, msg = await check_fanart_api_key_valid("bad-key")
            self.assertFalse(valid)
            self.assertEqual(msg, "Invalid Fanart.tv API key")


class TestCatalogFanartWarming(unittest.TestCase):
    def test_cached_miss_is_not_requeued_and_queue_is_deduplicated(self):
        from app.lib.meta_providers import enrich_catalog_metas_artwork

        user = {"metadata_provider": "custom", "meta_backdrop_provider": "fanarttv"}
        items = [
            {"id": "kitsu:99999991", "type": "series", "anilist_id": "99999101", "poster": "https://p/1.jpg"},
            {"id": "kitsu:99999991", "type": "series", "anilist_id": "99999101", "poster": "https://p/1.jpg"},
            {"id": "kitsu:99999992", "type": "series", "anilist_id": "99999102", "poster": "https://p/2.jpg"},
            {"id": "kitsu:99999992", "type": "series", "anilist_id": "99999102", "poster": "https://p/2.jpg"},
        ]
        anizp_docs = [
            {"key": "al_99999101", "data": {"mappings": {"thetvdb_id": 111}}},
            {"key": "al_99999102", "data": {"mappings": {"thetvdb_id": 222}}},
        ]
        queued = []

        def fake_create_task(coro):
            queued.append(coro.cr_frame.f_locals.get("items"))
            coro.close()

        loop = MagicMock()
        loop.create_task.side_effect = fake_create_task
        with patch("app.services.db.db.anizp_meta_cache") as anizp, patch(
            "app.services.db.db.fanart_meta_cache"
        ) as fanart_cache, patch("app.services.db.db.cinemeta_meta_cache") as cin, patch(
            "app.services.db.db.id_cache"
        ) as ids, patch("asyncio.get_running_loop", return_value=loop):
            anizp.find.return_value = anizp_docs
            cin.find.return_value = []
            ids.find.return_value = []
            # tvdb 111 is a cached miss (data {}); tvdb 222 is not cached at all
            fanart_cache.find.return_value = [{"kind": "tv", "ext_id": "111", "data": {}}]
            enrich_catalog_metas_artwork(items, user)

        fanart_batches = [q for q in queued if q and isinstance(q[0], tuple)]
        self.assertEqual(len(fanart_batches), 1)
        self.assertEqual([(k, e) for (k, e, _ck) in fanart_batches[0]], [("tv", "222")])


if __name__ == "__main__":
    unittest.main()
