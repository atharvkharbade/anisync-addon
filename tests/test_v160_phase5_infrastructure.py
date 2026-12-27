import tests  # noqa: F401  isort: skip

import unittest
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import httpx

from app.api import anilist
from app.services.recommendations import cache, fetchers, shared_cache


class InfrastructureTest(unittest.IsolatedAsyncioTestCase):
    async def test_public_recs_request_only_missing_seeds_and_cache_empty(self):
        size = fetchers.SEED_PAGE_SIZE
        cached = {
            "anilist:1": {"items": [{"rating": 5}], "pages": 1, "per_page": size, "has_next": False},
            # Cached before paging, with another page size: fetched again.
            "anilist:3": {"items": [{"rating": 4}]},
        }
        with (
            patch.object(fetchers, "cached_seed_docs", return_value=cached),
            patch.object(fetchers, "save_seed_rows") as save,
            patch.object(anilist, "_gql", AsyncMock(return_value={"data": {
                "page_0": {"recommendations": []}, "page_1": {"recommendations": []},
            }})) as gql,
        ):
            rows = await fetchers.get_anilist_seed_rows(None, [1, 2, 1, 3])
        self.assertEqual(rows, {1: [{"rating": 5}], 2: [], 3: []})
        self.assertEqual(gql.await_args.args[2], {"mediaId0": 2, "page0": 1, "mediaId1": 3, "page1": 1})
        state = {"pages": 1, "per_page": size, "has_next": False}
        save.assert_called_once_with({"anilist:2": [], "anilist:3": []}, {"anilist:2": state, "anilist:3": state})

    async def test_seed_reads_more_pages_only_while_it_wants_more(self):
        def rec(aid):
            return {"rating": 1, "mediaRecommendation": {"id": aid}}

        pages = {1: [rec(1), rec(2)], 2: [rec(3)], 3: [rec(4)]}

        async def gql(_token, _query, variables):
            page = variables["page0"]
            return {"data": {"page_0": {"pageInfo": {"hasNextPage": page < 3}, "recommendations": pages[page]}}}

        with (
            patch.object(fetchers, "cached_seed_docs", return_value={}),
            patch.object(fetchers, "save_seed_rows") as save,
            patch.object(anilist, "_gql", AsyncMock(side_effect=gql)) as query,
        ):
            # Wants three titles: stops after page 2 although AniList has a third page.
            rows = await fetchers.get_anilist_seed_rows(None, [7], wants_more=lambda items: len(items) < 3)
        self.assertEqual(rows, {7: [rec(1), rec(2), rec(3)]})
        self.assertEqual(query.await_count, 2)
        self.assertEqual(save.call_args.args[1], {"anilist:7": {"pages": 2, "per_page": fetchers.SEED_PAGE_SIZE,
                                                               "has_next": True}})

        with (
            patch.object(fetchers, "cached_seed_docs", return_value={}),
            patch.object(fetchers, "save_seed_rows"),
            patch.object(anilist, "_gql", AsyncMock(side_effect=[
                await gql(None, None, {"page0": 1}), anilist.AnilistRecommendationDeferred("budget"),
            ])),
        ):
            # A later page failing keeps the first page instead of dropping the seed.
            rows = await fetchers.get_anilist_seed_rows(None, [7], wants_more=lambda items: True)
        self.assertEqual(rows, {7: [rec(1), rec(2)]})

    async def test_warm_cache_still_reads_the_next_page_when_wanted(self):
        # Page 1 cached by an earlier rebuild: the seed must still get page 2.
        cached = {"anilist:7": {"items": [{"rating": 1, "mediaRecommendation": {"id": 1}}], "pages": 1,
                                "per_page": fetchers.SEED_PAGE_SIZE, "has_next": True}}
        page_two = {"data": {"page_0": {"pageInfo": {"hasNextPage": False},
                                        "recommendations": [{"rating": 1, "mediaRecommendation": {"id": 2}}]}}}
        with (
            patch.object(fetchers, "cached_seed_docs", return_value=cached),
            patch.object(fetchers, "save_seed_rows") as save,
            patch.object(anilist, "_gql", AsyncMock(return_value=page_two)) as gql,
        ):
            rows = await fetchers.get_anilist_seed_rows(None, [7], wants_more=lambda items: len(items) < 2)
        self.assertEqual([rec["mediaRecommendation"]["id"] for rec in rows[7]], [1, 2])
        self.assertEqual(gql.await_args.args[2], {"mediaId0": 7, "page0": 2})
        self.assertEqual(save.call_args.args[1]["anilist:7"]["pages"], 2)

        # Nothing wanted: a warm cache makes no request at all.
        with (
            patch.object(fetchers, "cached_seed_docs", return_value=cached),
            patch.object(anilist, "_gql", AsyncMock()) as idle,
        ):
            await fetchers.get_anilist_seed_rows(None, [7], wants_more=lambda items: False)
            await fetchers.get_anilist_seed_rows(None, [7])
        idle.assert_not_awaited()

    async def test_discovery_collects_pages_until_enough_and_keeps_partial_results(self):
        from app.services.recommendations import shared_cache

        pages = {1: ([{"id": 1}], True), 2: ([{"id": 2}], True), 3: ([{"id": 3}], True)}
        with patch.object(shared_cache, "get_discovery_page", AsyncMock(side_effect=lambda *a: pages[a[5]])) as page:
            items = await shared_cache.collect_discovery("k", "q", {}, ("Page",), "media", lambda got: len(got) >= 2)
        self.assertEqual(items, [{"id": 1}, {"id": 2}])
        self.assertEqual(page.await_count, 2)

        with patch.object(shared_cache, "get_discovery_page", AsyncMock(side_effect=[
            ([{"id": 1}], True), anilist.AnilistRecommendationDeferred("budget"),
        ])):
            items = await shared_cache.collect_discovery("k", "q", {}, ("Page",), "media", lambda got: False)
        self.assertEqual(items, [{"id": 1}])

        with patch.object(shared_cache, "get_discovery_page", AsyncMock(
            side_effect=anilist.AnilistRecommendationDeferred("budget"),
        )), self.assertRaises(anilist.AnilistRecommendationDeferred):
            await shared_cache.collect_discovery("k", "q", {}, ("Page",), "media", lambda got: False)

    async def test_extra_pages_use_their_own_allowance(self):
        budget = shared_cache.AniListBudget()
        with patch.object(shared_cache, "_claim_attempt", return_value=None):
            for _ in range(shared_cache.CONTINUATION_LIMIT):
                with shared_cache.continuation_pages():
                    await budget.before_attempt()
            with shared_cache.continuation_pages(), self.assertRaises(anilist.AnilistRecommendationDeferred):
                await budget.before_attempt()
            # Spent extra pages leave every regular attempt for the lookups a rebuild needs.
            for _ in range(budget.limit):
                await budget.before_attempt()
        self.assertEqual((budget.attempts, budget.continuation_attempts), (budget.limit, shared_cache.CONTINUATION_LIMIT))

        late = shared_cache.AniListBudget()
        late.deadline = shared_cache.monotonic() + shared_cache.CONTINUATION_RESERVE_SECONDS - 1
        with patch.object(shared_cache, "_claim_attempt", return_value=None):
            with shared_cache.continuation_pages(), self.assertRaises(anilist.AnilistRecommendationDeferred):
                await late.before_attempt()
            await late.before_attempt()

    async def test_each_gql_retry_counts_as_an_attempt(self):
        client = MagicMock()
        request = httpx.Request("POST", anilist.ANILIST_URL)
        client.post = AsyncMock(
            side_effect=[
                httpx.Response(429, headers={"Retry-After": "0"}, request=request),
                httpx.Response(200, json={"data": {}}, request=request),
            ]
        )
        budget = shared_cache.AniListBudget()
        token = anilist.recommendation_attempt_budget.set(budget)
        try:
            with (
                patch.object(anilist, "get_client", return_value=client),
                patch.object(shared_cache, "_claim_attempt", return_value=None),
                patch.object(shared_cache, "quota"),
            ):
                await anilist._gql(None, "query {}", {})
        finally:
            anilist.recommendation_attempt_budget.reset(token)
        self.assertEqual(budget.attempts, 2)

    async def test_exhausted_warm_attempt_budget(self):
        budget = shared_cache.AniListBudget(attempts=8)
        with self.assertRaises(anilist.AnilistRecommendationDeferred):
            await budget.before_attempt()

    async def test_lock_loser_skips_rebuild(self):
        with (
            patch.object(cache, "get_user", return_value={"uid": "u", "enable_recommendations": True}),
            patch.object(cache, "claim_write_lease", return_value=None),
            patch(
                "app.services.recommendations.engine._update_recommendations_cache_impl", new_callable=AsyncMock
            ) as rebuild,
        ):
            await cache.update_recommendations_cache("manifest-token")
        rebuild.assert_not_awaited()

    def test_publication_is_fenced_by_owner_and_expiry(self):
        with patch.object(cache, "recommendations_cache_collection") as collection:
            collection.update_one.return_value.matched_count = 0
            self.assertFalse(cache.publish_recommendations("u", "owner", {"rec_items": []}))
        query = collection.update_one.call_args.args[0]
        self.assertEqual(query["lease_owner"], "owner")
        self.assertLessEqual(query["lease_until"]["$gt"], datetime.now(UTC))
