import tests  # noqa: F401  isort: skip

import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import httpx

from app.api.anilist import _gql
from app.services.recommendations import cache as rec_cache
from run import app


class TestHardeningItems(unittest.IsolatedAsyncioTestCase):

    async def test_anilist_retry_after_capped(self):
        """Test AniList 429 Retry-After is capped at 5s and raises on last attempt."""
        resp_429 = MagicMock(spec=httpx.Response)
        resp_429.status_code = 429
        resp_429.headers = {"Retry-After": "60"}
        resp_429.raise_for_status = MagicMock(side_effect=httpx.HTTPStatusError("Rate limited", request=MagicMock(), response=resp_429))

        mock_client = MagicMock()
        mock_client.post = AsyncMock(return_value=resp_429)

        with patch("app.api.anilist.get_client", return_value=mock_client), \
             patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
            with self.assertRaises(httpx.HTTPStatusError):
                await _gql(None, "query { dummy }")

            # 4 retries total (attempts 0, 1, 2 sleep min(60, 5.0) = 5.0; attempt 3 raises)
            self.assertEqual(mock_sleep.call_count, 3)
            for call in mock_sleep.call_args_list:
                self.assertEqual(call.args[0], 5.0)

    async def test_recommendations_background_tasks_retention(self):
        """Test that background tasks are held in _background_tasks set until completion."""
        rec_cache._background_tasks.clear()

        # Test trigger_popular_fallbacks_update_background
        async def fake_loop():
            await asyncio.sleep(0.01)

        with patch("app.services.recommendations.cache.popular_fallbacks_loop", side_effect=fake_loop):
            rec_cache.trigger_popular_fallbacks_update_background()
            self.assertEqual(len(rec_cache._background_tasks), 1)
            # Await the task to finish
            task = list(rec_cache._background_tasks)[0]
            await task
            # Give callback a microtick to run
            await asyncio.sleep(0.001)
            self.assertEqual(len(rec_cache._background_tasks), 0)

        # Test trigger_recommendation_update_background
        async def fake_update(uid, force=False):
            await asyncio.sleep(0.01)

        with patch("app.services.recommendations.cache.get_user", return_value={"uid": "u1", "enable_recommendations": True}), \
             patch("app.services.recommendations.cache.recommendations_cache_collection") as cache_collection, \
             patch("app.services.recommendations.cache.uniform", return_value=0), \
             patch("app.services.recommendations.cache.update_recommendations_cache", side_effect=fake_update):
            cache_collection.find_one.return_value = None
            rec_cache.trigger_recommendation_update_background("u1")
            self.assertEqual(len(rec_cache._background_tasks), 1)
            task = list(rec_cache._background_tasks)[0]
            await task
            await asyncio.sleep(0.001)
            self.assertEqual(len(rec_cache._background_tasks), 0)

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


if __name__ == "__main__":
    unittest.main()
