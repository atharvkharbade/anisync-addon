import tests  # noqa: F401  isort: skip

import time
import unittest
from datetime import UTC, datetime, timedelta
from time import monotonic
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import httpx
import mongomock

from app.api import anilist
from app.api import anilist as anilist_api
from app.api import mal as mal_api
from app.api.anilist import _gql
from app.routes.meta import fetchers as meta_fetchers
from app.routes.meta import headers as meta_headers
from app.services import anilist_service
from app.services import db as root_db
from app.services.db import tokens as db_tokens
from app.services.recommendations import shared_cache
from tests.show_pages import test_tracker_status as status_tests

URL = anilist_api.ANILIST_URL


def _resp(status: int, body: dict | None = None, headers: dict | None = None) -> httpx.Response:
    return httpx.Response(status, json=body or {}, headers=headers or {}, request=httpx.Request("POST", URL))


class _FakeClient:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    async def post(self, url, json=None, headers=None, timeout=None):
        self.calls.append(headers or {})
        item = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        if isinstance(item, Exception):
            raise item
        return item


class TestGqlRetries(unittest.IsolatedAsyncioTestCase):
    async def _run(self, client, **kwargs):
        with patch.object(anilist_api, "get_client", return_value=client), patch.object(
            anilist_api.asyncio, "sleep", AsyncMock()
        ):
            return await anilist_api._gql("tok", "query {}", **kwargs)

    async def test_404_and_400_are_not_retried(self):
        for status in (404, 400):
            client = _FakeClient(_resp(status))
            with self.assertRaises(httpx.HTTPStatusError):
                await self._run(client)
            self.assertEqual(len(client.calls), 1, status)

    async def test_500_and_timeouts_still_retry(self):
        client = _FakeClient(_resp(500), _resp(200, {"data": {"ok": 1}}))
        self.assertEqual(await self._run(client), {"data": {"ok": 1}})
        self.assertEqual(len(client.calls), 2)

        client = _FakeClient(httpx.ReadTimeout("slow"), _resp(200, {"data": {"ok": 2}}))
        self.assertEqual(await self._run(client), {"data": {"ok": 2}})
        self.assertEqual(len(client.calls), 2)

    async def test_429_without_retry_raises_after_one_call(self):
        client = _FakeClient(_resp(429, headers={"Retry-After": "30"}))
        with self.assertRaises(httpx.HTTPStatusError) as ctx:
            await self._run(client, retry_429=False)
        self.assertEqual(ctx.exception.response.status_code, 429)
        self.assertEqual(len(client.calls), 1)

    async def test_default_429_still_waits_and_retries(self):
        client = _FakeClient(_resp(429, headers={"Retry-After": "1"}), _resp(200, {"data": {"ok": 3}}))
        self.assertEqual(await self._run(client), {"data": {"ok": 3}})
        self.assertEqual(len(client.calls), 2)

    async def test_invalid_token_still_detected(self):
        client = _FakeClient(_resp(401))
        with self.assertRaises(anilist_api.AnilistTokenInvalidError):
            await self._run(client)
        client = _FakeClient(_resp(400, {"errors": [{"message": "Invalid token"}]}))
        with self.assertRaises(anilist_api.AnilistTokenInvalidError):
            await self._run(client)
        self.assertEqual(len(client.calls), 1)


class TestPublicMediaFetch(unittest.IsolatedAsyncioTestCase):
    async def test_public_media_sends_no_token_and_uses_shared_cache(self):
        media = {"id": 5, "title": {"romaji": "X"}}
        client = _FakeClient(_resp(200, {"data": {"Media": media}}))
        cache_get = Mock(return_value=None)
        cache_set = Mock()
        with patch.object(anilist_api, "get_client", return_value=client), patch.object(
            root_db, "get_cached_anilist_media", cache_get
        ), patch.object(root_db, "cache_anilist_media", cache_set):
            self.assertEqual(await anilist_api.get_public_media(5), media)
        self.assertNotIn("Authorization", client.calls[0])
        cache_get.assert_called_once_with(5)
        cache_set.assert_called_once_with(5, media)

    async def test_public_media_cache_hit_makes_no_request(self):
        client = _FakeClient(_resp(500))
        with patch.object(anilist_api, "get_client", return_value=client), patch.object(
            root_db, "get_cached_anilist_media", Mock(return_value={"id": 5})
        ):
            self.assertEqual(await anilist_api.get_public_media(5), {"id": 5})
        self.assertEqual(client.calls, [])

    def test_public_query_has_no_list_entry(self):
        self.assertNotIn("mediaListEntry", anilist_api.PUBLIC_MEDIA_QUERY)
        self.assertIn("mediaListEntry", anilist_api.MEDIA_QUERY)

    async def test_meta_fetcher_uses_public_media(self):
        user = {"uid": "u1", "anilist_token": "secret", "meta_providers": {"poster": "anilist"}}
        public = AsyncMock(return_value={"id": 7})
        status = AsyncMock(side_effect=AssertionError("user token must not be used"))
        with patch.object(anilist_api, "get_public_media", public), patch.object(
            anilist_api, "get_media_status", status
        ), patch("app.lib.meta_providers.get_effective_meta_providers", return_value={
            "synopsis": "anilist", "poster": "anilist", "airing": "anilist",
        }):
            _, al = await meta_fetchers.fetch_provider_overrides(user, None, "7")
        public.assert_awaited_once_with(7)
        self.assertEqual(al, {"id": 7})

    async def test_scrobble_still_uses_token_and_list_entry(self):
        media = {"id": 9, "episodes": 12, "mediaListEntry": {"progress": 3, "status": "CURRENT"}}
        gql = AsyncMock(return_value={"data": {"Media": media}})
        with patch.object(anilist_api, "_gql", gql), patch.object(root_db, "cache_anilist_media", Mock()):
            got = await anilist_api.get_media_status("tok", 9, use_cache=False)
        self.assertEqual(gql.await_args.args[0], "tok")
        self.assertIs(gql.await_args.args[1], anilist_api.MEDIA_QUERY)
        self.assertEqual(got["mediaListEntry"]["progress"], 3)
        self.assertIn("use_cache=False", open(anilist_service.__file__).read())


class TestRateLimitHelpers(unittest.TestCase):
    def setUp(self):
        self.users = mongomock.MongoClient()["al429"].get_collection("users")
        self.users.insert_one({"uid": "u1"})
        p = patch.object(db_tokens, "users_collection", self.users)
        p.start()
        self.addCleanup(p.stop)

    def test_seconds_clamped(self):
        self.assertEqual(db_tokens.anilist_rate_limit_seconds(None), 60)
        self.assertEqual(db_tokens.anilist_rate_limit_seconds("5"), 30)
        self.assertEqual(db_tokens.anilist_rate_limit_seconds("90"), 90)
        self.assertEqual(db_tokens.anilist_rate_limit_seconds("900"), 120)
        self.assertEqual(db_tokens.anilist_rate_limit_seconds("soon"), 60)

    def test_later_pause_wins(self):
        db_tokens.set_anilist_rate_limited("u1", 120)
        long_until = self.users.find_one({"uid": "u1"})["anilist_rate_limited_until"]
        db_tokens.set_anilist_rate_limited("u1", 30)
        self.assertEqual(self.users.find_one({"uid": "u1"})["anilist_rate_limited_until"], long_until)
        self.assertTrue(db_tokens.is_anilist_rate_limited(self.users.find_one({"uid": "u1"})))

    def test_expired_pause(self):
        self.assertFalse(db_tokens.is_anilist_rate_limited({"anilist_rate_limited_until": time.time() - 1}))
        self.assertFalse(db_tokens.is_anilist_rate_limited({}))

    def test_independent_of_auth_cooldown(self):
        paused = {"anilist_rate_limited_until": time.time() + 60}
        self.assertFalse(db_tokens.is_anilist_in_cooldown(paused))
        self.assertFalse(db_tokens.is_anilist_rate_limited({"anilist_last_auth_error_at": time.time()}))


class TestAnilistStatusLookup(status_tests.TestStatusAndProgress):
    """Reuses the B2 meta fixtures; the inherited B2 tests run there, not here."""

    def setUp(self):
        super().setUp()
        meta_headers._anilist_lookup_times.clear()
        meta_headers._anilist_paused_until.clear()
        self.stack.enter_context(patch.object(db_tokens, "users_collection", self.users))
        self.stack.enter_context(patch.object(root_db, "reset_anilist_error_counter", Mock()))
        self.addCleanup(meta_headers._anilist_lookup_times.clear)
        self.addCleanup(meta_headers._anilist_paused_until.clear)

    def _al_user(self, **extra):
        self.db.get_collection("user_anime_status_cache").delete_many({"uid": self.uid})
        return self._seed_user(
            anilist_enabled=True, anilist_token="tok-al", anilist_id="77",
            spoiler_protection="off", show_watched_tags=False, **extra,
        )

    def _gql(self, *outcomes):
        mock = AsyncMock(side_effect=list(outcomes))
        self.stack.enter_context(patch.object(anilist_api, "_gql", mock))
        return mock

    @staticmethod
    def _err(status, headers=None):
        resp = _resp(status, headers=headers)
        return httpx.HTTPStatusError("x", request=resp.request, response=resp)

    async def _status(self, user, **ids):
        return await meta_headers.resolve_user_status(user, self.uid, **(ids or {"anilist_id": "200"}))

    async def test_404_means_not_on_list(self):
        user = self._al_user()
        gql = self._gql(self._err(404))
        self.assertEqual(await self._status(user), (None, None, False))
        self.assertFalse(gql.await_args.kwargs["retry_429"])

    async def test_found_entry_still_returned(self):
        user = self._al_user()
        self._gql({"data": {"MediaList": {"status": "CURRENT", "progress": 2, "score": 0, "media": {"episodes": 6}}}})
        header, chosen, failed = await self._status(user)
        self.assertEqual(chosen["progress"], 2)
        self.assertFalse(failed)

    async def test_429_pauses_then_skips_anilist(self):
        user = self._al_user()
        gql = self._gql(self._err(429, {"Retry-After": "45"}))
        self.assertEqual(await self._status(user), (None, None, True))
        stored = self.users.find_one({"uid": self.uid})["anilist_rate_limited_until"]
        self.assertAlmostEqual(stored - time.time(), 45, delta=3)

        # Same worker, user loaded before the pause: still skipped, still unknown.
        self.assertEqual(await self._status(user, anilist_id="201"), (None, None, True))
        # Other worker (no local copy), fresh user doc: skipped too.
        meta_headers._anilist_paused_until.clear()
        fresh = self.users.find_one({"uid": self.uid})
        self.assertEqual(await self._status(fresh, anilist_id="202"), (None, None, True))
        self.assertEqual(gql.await_count, 1)

    async def test_pause_with_mal_not_listed_is_unknown(self):
        user = self._al_user(mal_enabled=True, mal_access_token="tok-mal", anilist_rate_limited_until=time.time() + 60)
        gql = self._gql()
        self.stack.enter_context(patch.object(root_db, "get_or_refresh_mal_token", AsyncMock(return_value="tok-mal")))
        self.stack.enter_context(patch.object(root_db, "reset_mal_error_counter", Mock()))
        self.stack.enter_context(patch.object(mal_api, "get_anime_details", AsyncMock(return_value={"num_episodes": 6})))
        self.assertEqual(await self._status(user, mal_id="100", anilist_id="200"), (None, None, True))
        gql.assert_not_awaited()

    async def test_pause_with_mal_listed_uses_mal(self):
        user = self._al_user(mal_enabled=True, mal_access_token="tok-mal", anilist_rate_limited_until=time.time() + 60)
        self._gql()
        details = {"num_episodes": 6, "my_list_status": {"status": "watching", "num_episodes_watched": 4, "score": 0}}
        self.stack.enter_context(patch.object(root_db, "get_or_refresh_mal_token", AsyncMock(return_value="tok-mal")))
        self.stack.enter_context(patch.object(root_db, "reset_mal_error_counter", Mock()))
        self.stack.enter_context(patch.object(mal_api, "get_anime_details", AsyncMock(return_value=details)))
        _, chosen, failed = await self._status(user, mal_id="100", anilist_id="200")
        self.assertEqual((chosen["tracker"], chosen["progress"], failed), ("mal", 4, False))

    async def test_expired_pause_uses_anilist_again(self):
        user = self._al_user(anilist_rate_limited_until=time.time() - 1)
        gql = self._gql(self._err(404))
        self.assertEqual(await self._status(user), (None, None, False))
        gql.assert_awaited_once()

    async def test_auth_cooldown_is_not_reported_as_unknown(self):
        user = self._al_user(anilist_last_auth_error_at=time.time())
        gql = self._gql()
        self.assertEqual(await self._status(user), (None, None, False))
        gql.assert_not_awaited()

    async def test_anilist_limit_of_five(self):
        user = self._al_user()
        gql = self._gql(*[self._err(404)] * 5)
        for n in range(5):
            self.assertEqual(await self._status(user, anilist_id=str(300 + n)), (None, None, False))
        self.assertEqual(await self._status(user, anilist_id="399"), (None, None, True))
        self.assertEqual(gql.await_count, 5)

    async def test_mal_answers_do_not_count_against_anilist_limit(self):
        user = self._al_user(mal_enabled=True, mal_access_token="tok-mal")
        self._gql()
        details = {"num_episodes": 6, "my_list_status": {"status": "watching", "num_episodes_watched": 1, "score": 0}}
        self.stack.enter_context(patch.object(root_db, "get_or_refresh_mal_token", AsyncMock(return_value="tok-mal")))
        self.stack.enter_context(patch.object(root_db, "reset_mal_error_counter", Mock()))
        self.stack.enter_context(patch.object(mal_api, "get_anime_details", AsyncMock(return_value=details)))
        for n in range(8):
            self.db.get_collection("user_anime_status_cache").delete_many({"uid": self.uid})
            _, chosen, _ = await self._status(user, mal_id=str(100 + n), anilist_id=str(200 + n))
            self.assertEqual(chosen["tracker"], "mal")
        self.assertEqual(meta_headers._anilist_lookup_times.get(self.uid, []), [])

    async def test_pause_from_other_request_during_mal_head_start(self):
        """B checked the pause, waited on MAL, and A's 429 landed in between."""
        import asyncio

        user = self._al_user(mal_enabled=True, mal_access_token="tok-mal")
        gql = self._gql(self._err(429, {"Retry-After": "60"}))

        async def slow_mal(*_a, **_k):
            await asyncio.sleep(1.0)
            return {"num_episodes": 6}

        self.stack.enter_context(patch.object(root_db, "get_or_refresh_mal_token", AsyncMock(return_value="tok-mal")))
        self.stack.enter_context(patch.object(root_db, "reset_mal_error_counter", Mock()))
        self.stack.enter_context(patch.object(mal_api, "get_anime_details", slow_mal))

        b = asyncio.create_task(self._status(user, mal_id="100", anilist_id="200"))  # MAL head start first
        await asyncio.sleep(0.05)
        a = await self._status(user, anilist_id="201")  # AniList only: 429 right away
        self.assertEqual(a, (None, None, True))
        self.assertEqual(await b, (None, None, True))
        self.assertEqual(gql.await_count, 1)

    async def test_pause_kept_when_kitsu_save_fails(self):
        from app.services.db import watchlist as wl

        user = self._al_user(
            kitsu_link_id="kl-b2", kitsu_enabled=True, anilist_rate_limited_until=time.time() + 60,
        )
        self._gql()
        entry = {"status": "current", "progress": 2, "anime": {"episodeCount": 6}}
        self.stack.enter_context(patch.object(meta_headers, "_fetch_kitsu_entry", AsyncMock(return_value=(entry, False))))
        self.stack.enter_context(patch.object(wl, "save_kitsu_anime_status", Mock(return_value=False)))
        self.assertEqual(await self._status(user, anilist_id="200", kitsu_id="10"), (None, None, True))

    async def test_paused_anilist_only_page_gets_short_cache(self):
        user = self._al_user(anilist_rate_limited_until=time.time() + 60)
        gql = self._gql()
        resp, meta = await self._run_meta(user)
        gql.assert_not_awaited()
        self.assertNotIn("[Status:", meta.get("description") or "")
        self.assertEqual(resp.headers["Cache-Control"], "public, max-age=300, stale-while-revalidate=600")


# The inherited B2 tests already run in their own module.
for _name in [n for n in vars(status_tests.TestStatusAndProgress) if n.startswith("test_")]:
    if _name not in vars(TestAnilistStatusLookup):
        setattr(TestAnilistStatusLookup, _name, None)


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


class TestRetryAfter(unittest.IsolatedAsyncioTestCase):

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
