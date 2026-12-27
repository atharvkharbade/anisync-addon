"""Unit tests for ID resolver chain-miss caching and AniList token quota isolation."""

import tests  # noqa: F401  isort: skip

import unittest
from datetime import UTC, datetime, timedelta
from time import monotonic
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import mongomock

from app.api import anilist
from app.lib.id_resolver import resolvers
from app.services.db import ids as db_ids
from app.services.recommendations import shared_cache


class TestChainMissCaching(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.mock_client = mongomock.MongoClient()
        self.mock_db = self.mock_client["anisync_test"]
        self.id_cache = self.mock_db["id_cache"]
        self.misses = self.mock_db["id_fallback_misses"]

        self._patches = [
            patch.object(db_ids, "id_cache_collection", self.id_cache),
            patch.object(db_ids, "id_fallback_misses_collection", self.misses),
            patch.object(resolvers, "id_cache_collection", self.id_cache),
            patch.object(resolvers, "id_fallback_misses_collection", self.misses),
            patch.object(resolvers, "db", self.mock_db),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()

    def _miss_ttl(self, source: str, source_id: str) -> timedelta:
        doc = self.misses.find_one({"source": source, "source_id": source_id})
        self.assertIsNotNone(doc, f"Expected miss record for {source}:{source_id}")
        return doc["expires_at"] - doc["updated_at"]

    async def test_mal_chain_miss_skips_all_http_calls(self):
        db_ids.record_fallback_miss("mal_chain", "12345", "No Kitsu mapping", ttl_hours=24)
        client = MagicMock()
        client.get = AsyncMock()
        with patch.object(resolvers, "get_client", return_value=client):
            result = await resolvers.resolve_mal_to_kitsu("12345")
        self.assertIsNone(result)
        client.get.assert_not_awaited()

    async def test_anilist_chain_miss_skips_all_http_calls(self):
        db_ids.record_fallback_miss("anilist_chain", "54321", "No Kitsu mapping", ttl_hours=24)
        client = MagicMock()
        client.get = AsyncMock()
        with patch.object(resolvers, "get_client", return_value=client):
            result = await resolvers.resolve_anilist_to_kitsu("54321")
        self.assertIsNone(result)
        client.get.assert_not_awaited()

    async def test_cached_id_wins_over_chain_miss(self):
        db_ids.record_fallback_miss("mal_chain", "12345", "No Kitsu mapping", ttl_hours=24)
        db_ids.cache_ids("999", mal_id="12345", anilist_id="54321")
        client = MagicMock()
        client.get = AsyncMock()
        with patch.object(resolvers, "get_client", return_value=client):
            self.assertEqual(await resolvers.resolve_mal_to_kitsu("12345"), "999")
            self.assertEqual(await resolvers.resolve_anilist_to_kitsu("54321"), "999")
        client.get.assert_not_awaited()

    async def test_definite_mal_chain_miss_records_24h(self):
        async def fake_get(url, **_kwargs):
            if "arm.haglund.dev" in url:
                return MagicMock(status_code=200, json=MagicMock(return_value={}))
            if "malsync" in url:
                return MagicMock(status_code=404)
            if "kitsu.io" in url:
                return MagicMock(status_code=200, json=MagicMock(return_value={"data": []}))
            raise AssertionError(f"Unexpected URL: {url}")

        client = MagicMock(get=AsyncMock(side_effect=fake_get))

        async def fake_title_fallback(*_args, **_kwargs):
            db_ids.record_fallback_miss("mal", "1001", "No candidate passed Kitsu gates", ttl_hours=24)
            return None

        with (
            patch.object(resolvers, "get_client", return_value=client),
            patch.object(resolvers, "ensure_fribb_mappings", AsyncMock()),
            patch.object(resolvers, "fetch_anime_info_by_mal_id", AsyncMock(return_value={"titles": ["Test"]})),
            patch.object(resolvers, "_verified_title_fallback", AsyncMock(side_effect=fake_title_fallback)),
        ):
            result = await resolvers.resolve_mal_to_kitsu("1001")

        self.assertIsNone(result)
        self.assertEqual(self._miss_ttl("mal_chain", "1001"), timedelta(hours=24))

    async def test_malsync_429_records_1h_chain_miss(self):
        async def fake_get(url, **_kwargs):
            if "arm.haglund.dev" in url:
                return MagicMock(status_code=200, json=MagicMock(return_value={}))
            if "malsync" in url:
                return MagicMock(status_code=429)
            if "kitsu.io" in url:
                return MagicMock(status_code=200, json=MagicMock(return_value={"data": []}))
            raise AssertionError(f"Unexpected URL: {url}")

        client = MagicMock(get=AsyncMock(side_effect=fake_get))
        with (
            patch.object(resolvers, "get_client", return_value=client),
            patch.object(resolvers, "ensure_fribb_mappings", AsyncMock()),
            patch.object(resolvers, "fetch_anime_info_by_mal_id", AsyncMock(return_value={"titles": ["Test"]})),
            patch.object(resolvers, "_verified_title_fallback", AsyncMock(return_value=None)),
        ):
            result = await resolvers.resolve_mal_to_kitsu("1002")

        self.assertIsNone(result)
        self.assertEqual(self._miss_ttl("mal_chain", "1002"), timedelta(hours=1))

    async def test_kitsu_mappings_503_records_1h_chain_miss(self):
        async def fake_get(url, **_kwargs):
            if "arm.haglund.dev" in url:
                return MagicMock(status_code=200, json=MagicMock(return_value={}))
            if "malsync" in url:
                return MagicMock(status_code=404)
            if "kitsu.io" in url:
                return MagicMock(status_code=503)
            raise AssertionError(f"Unexpected URL: {url}")

        client = MagicMock(get=AsyncMock(side_effect=fake_get))
        with (
            patch.object(resolvers, "get_client", return_value=client),
            patch.object(resolvers, "ensure_fribb_mappings", AsyncMock()),
            patch.object(resolvers, "fetch_anime_info_by_mal_id", AsyncMock(return_value={"titles": ["Test"]})),
            patch.object(resolvers, "_verified_title_fallback", AsyncMock(return_value=None)),
        ):
            result = await resolvers.resolve_mal_to_kitsu("1003")

        self.assertIsNone(result)
        self.assertEqual(self._miss_ttl("mal_chain", "1003"), timedelta(hours=1))

    async def test_title_fallback_exception_records_1h_chain_miss(self):
        async def fake_get(url, **_kwargs):
            if "arm.haglund.dev" in url:
                return MagicMock(status_code=200, json=MagicMock(return_value={}))
            if "malsync" in url:
                return MagicMock(status_code=404)
            if "kitsu.io" in url:
                return MagicMock(status_code=200, json=MagicMock(return_value={"data": []}))
            raise AssertionError(f"Unexpected URL: {url}")

        client = MagicMock(get=AsyncMock(side_effect=fake_get))
        with (
            patch.object(resolvers, "get_client", return_value=client),
            patch.object(resolvers, "ensure_fribb_mappings", AsyncMock()),
            patch.object(resolvers, "fetch_anime_info_by_mal_id", AsyncMock(side_effect=RuntimeError("boom"))),
        ):
            result = await resolvers.resolve_mal_to_kitsu("1004")

        self.assertIsNone(result)
        self.assertEqual(self._miss_ttl("mal_chain", "1004"), timedelta(hours=1))

    async def test_title_fallback_1h_miss_propagates_to_1h_chain_miss(self):
        async def fake_get(url, **_kwargs):
            if "arm.haglund.dev" in url:
                return MagicMock(status_code=200, json=MagicMock(return_value={}))
            if "malsync" in url:
                return MagicMock(status_code=404)
            if "kitsu.io" in url:
                return MagicMock(status_code=200, json=MagicMock(return_value={"data": []}))
            raise AssertionError(f"Unexpected URL: {url}")

        async def fake_title_fallback(*_args, **_kwargs):
            db_ids.record_fallback_miss("mal", "1005", "Forward check incomplete", ttl_hours=1)
            return None

        client = MagicMock(get=AsyncMock(side_effect=fake_get))
        with (
            patch.object(resolvers, "get_client", return_value=client),
            patch.object(resolvers, "ensure_fribb_mappings", AsyncMock()),
            patch.object(resolvers, "fetch_anime_info_by_mal_id", AsyncMock(return_value={"titles": ["Test"]})),
            patch.object(resolvers, "_verified_title_fallback", AsyncMock(side_effect=fake_title_fallback)),
        ):
            result = await resolvers.resolve_mal_to_kitsu("1005")

        self.assertIsNone(result)
        self.assertEqual(self._miss_ttl("mal", "1005"), timedelta(hours=1))
        self.assertEqual(self._miss_ttl("mal_chain", "1005"), timedelta(hours=1))

    async def test_anilist_definite_and_uncertain_chain_misses(self):
        async def definite_get(url, **_kwargs):
            if "arm.haglund.dev" in url:
                return MagicMock(status_code=200, json=MagicMock(return_value={}))
            if "ani.zip" in url:
                return MagicMock(status_code=404)
            if "kitsu.io" in url:
                return MagicMock(status_code=200, json=MagicMock(return_value={"data": []}))
            raise AssertionError(f"Unexpected URL: {url}")

        async def fake_al_fallback(*_args, **_kwargs):
            db_ids.record_fallback_miss("anilist", "2001", "No candidate passed Kitsu gates", ttl_hours=24)
            return None

        client = MagicMock(get=AsyncMock(side_effect=definite_get))
        with (
            patch.object(resolvers, "get_client", return_value=client),
            patch.object(resolvers, "ensure_fribb_mappings", AsyncMock()),
            patch.object(resolvers, "fetch_anime_info_by_anilist_id", AsyncMock(return_value={"titles": ["Test"]})),
            patch.object(resolvers, "_verified_title_fallback", AsyncMock(side_effect=fake_al_fallback)),
        ):
            self.assertIsNone(await resolvers.resolve_anilist_to_kitsu("2001"))
        self.assertEqual(self._miss_ttl("anilist_chain", "2001"), timedelta(hours=24))

        async def uncertain_get(url, **_kwargs):
            if "arm.haglund.dev" in url:
                return MagicMock(status_code=200, json=MagicMock(return_value={}))
            if "ani.zip" in url:
                return MagicMock(status_code=429)
            if "kitsu.io" in url:
                return MagicMock(status_code=200, json=MagicMock(return_value={"data": []}))
            raise AssertionError(f"Unexpected URL: {url}")

        client = MagicMock(get=AsyncMock(side_effect=uncertain_get))
        with (
            patch.object(resolvers, "get_client", return_value=client),
            patch.object(resolvers, "ensure_fribb_mappings", AsyncMock()),
            patch.object(resolvers, "fetch_anime_info_by_anilist_id", AsyncMock(return_value={"titles": ["Test"]})),
            patch.object(resolvers, "_verified_title_fallback", AsyncMock(return_value=None)),
        ):
            self.assertIsNone(await resolvers.resolve_anilist_to_kitsu("2002"))
        self.assertEqual(self._miss_ttl("anilist_chain", "2002"), timedelta(hours=1))


class TestAniListTokenQuotaIsolation(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.mock_client = mongomock.MongoClient()
        self.mock_db = self.mock_client["anisync_test"]
        self.quota = self.mock_db["anime_rec_quota"]
        self._quota_patch = patch.object(shared_cache, "quota", self.quota)
        self._quota_patch.start()

    def tearDown(self):
        self._quota_patch.stop()

    async def test_token_429_does_not_set_global_retry_at(self):
        request = httpx.Request("POST", anilist.ANILIST_URL)
        client = MagicMock()
        client.post = AsyncMock(
            return_value=httpx.Response(429, headers={"Retry-After": "1"}, request=request)
        )
        budget = shared_cache.AniListBudget()
        budget_token = anilist.recommendation_attempt_budget.set(budget)
        try:
            with (
                patch.object(anilist, "get_client", return_value=client),
                patch.object(budget, "rate_limited", wraps=budget.rate_limited) as rate_limited,
                patch("app.api.anilist.asyncio.sleep", AsyncMock()),
            ):
                with self.assertRaises(httpx.HTTPStatusError):
                    await anilist._gql("user-token", "query {}", {})
        finally:
            anilist.recommendation_attempt_budget.reset(budget_token)

        rate_limited.assert_not_called()
        doc = self.quota.find_one({"_id": "anilist"})
        self.assertIsNone((doc or {}).get("retry_at"))

    async def test_anonymous_429_still_sets_global_retry_at(self):
        request = httpx.Request("POST", anilist.ANILIST_URL)
        client = MagicMock()
        client.post = AsyncMock(
            return_value=httpx.Response(429, headers={"Retry-After": "1"}, request=request)
        )
        self.quota.insert_one({"_id": "anilist", "attempts": []})
        budget = shared_cache.AniListBudget()
        budget_token = anilist.recommendation_attempt_budget.set(budget)
        try:
            with (
                patch.object(anilist, "get_client", return_value=client),
                patch.object(shared_cache, "_claim_attempt", return_value=None),
                patch.object(budget, "rate_limited", wraps=budget.rate_limited) as rate_limited,
                patch("app.api.anilist.asyncio.sleep", AsyncMock()),
            ):
                with self.assertRaises(httpx.HTTPStatusError):
                    await anilist._gql(None, "query {}", {})
        finally:
            anilist.recommendation_attempt_budget.reset(budget_token)

        self.assertGreaterEqual(rate_limited.call_count, 1)
        doc = self.quota.find_one({"_id": "anilist"})
        self.assertIsNotNone(doc.get("retry_at"))

    async def test_token_before_attempt_skips_shared_quota_and_retry_at(self):
        future_retry = datetime.now(UTC).replace(tzinfo=None) + timedelta(minutes=5)
        self.quota.insert_one({"_id": "anilist", "retry_at": future_retry, "attempts": []})
        budget = shared_cache.AniListBudget()

        with patch("app.services.recommendations.shared_cache.asyncio.sleep", AsyncMock()) as sleep:
            await budget.before_attempt(shared_quota=False)

        sleep.assert_not_awaited()
        self.assertEqual(budget.attempts, 1)
        doc = self.quota.find_one({"_id": "anilist"})
        self.assertEqual(doc["attempts"], [])

    async def test_token_before_attempt_enforces_limit_and_deadline(self):
        at_limit = shared_cache.AniListBudget(attempts=8)
        with self.assertRaises(anilist.AnilistRecommendationDeferred):
            await at_limit.before_attempt(shared_quota=False)

        expired = shared_cache.AniListBudget(deadline=monotonic() - 1)
        with self.assertRaises(anilist.AnilistRecommendationDeferred):
            await expired.before_attempt(shared_quota=False)

    async def test_token_429_long_retry_after_fails_fast_without_sleep(self):
        request = httpx.Request("POST", anilist.ANILIST_URL)
        client = MagicMock()
        client.post = AsyncMock(
            return_value=httpx.Response(429, headers={"Retry-After": "60"}, request=request)
        )
        budget = shared_cache.AniListBudget()
        budget_token = anilist.recommendation_attempt_budget.set(budget)
        try:
            with (
                patch.object(anilist, "get_client", return_value=client),
                patch("app.api.anilist.asyncio.sleep", AsyncMock()) as sleep,
            ):
                with self.assertRaises(httpx.HTTPStatusError) as ctx:
                    await anilist._gql("user-token", "query {}", {})
        finally:
            anilist.recommendation_attempt_budget.reset(budget_token)

        self.assertEqual(ctx.exception.response.status_code, 429)
        self.assertEqual(client.post.await_count, 1)
        sleep.assert_not_awaited()

    async def test_token_429_outside_a_rebuild_keeps_retrying(self):
        """Tracker sync has no budget, so a long Retry-After still gets the normal retries."""
        request = httpx.Request("POST", anilist.ANILIST_URL)
        client = MagicMock()
        client.post = AsyncMock(
            return_value=httpx.Response(429, headers={"Retry-After": "60"}, request=request)
        )
        with (
            patch.object(anilist, "get_client", return_value=client),
            patch("app.api.anilist.asyncio.sleep", AsyncMock()) as sleep,
        ):
            with self.assertRaises(httpx.HTTPStatusError):
                await anilist._gql("user-token", "query {}", {})
        self.assertEqual(client.post.await_count, 4)
        self.assertEqual(sleep.await_count, 3)


if __name__ == "__main__":
    unittest.main()
