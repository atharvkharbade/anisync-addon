import tests  # noqa: F401  isort: skip

import unittest
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import httpx

from app.api import anilist
from app.services.recommendations import cache, fetchers, shared_cache, slots
from app.services.recommendations.pipeline import candidates, slot_rows


class RebuildTest(unittest.IsolatedAsyncioTestCase):
    async def test_anonymous_cold_and_warm_requests_share_feature_and_seed_cache(self):
        def media(aid):
            return {
                "id": aid,
                "title": {"english": f"Series {aid}"},
                "genres": ["Fantasy"],
                "format": "TV",
                "description": "Synopsis",
                "isAdult": False,
                "averageScore": 80,
                "popularity": 10001,
                "startDate": {"year": 2025},
                "tags": [{"name": "Magic", "rank": 90}],
                "studios": {"nodes": [{"id": 9, "isAnimationStudio": True}]},
                "relations": {"edges": [{"relationType": "SEQUEL", "node": {"id": 500, "type": "ANIME"}}]}
                if aid == 101
                else {},
            }

        def mongo_collection():
            rows = {}

            def find(query):
                key = next(iter(query))
                return [row for row in rows.values() if row.get(key) in query[key]["$in"]]

            def bulk_write(updates):
                for update in updates:
                    update_one(update._filter, update._doc)

            def update_one(selector, update, **_options):
                key = selector["_id"]
                rows[key] = {**rows.get(key, selector), **update["$set"]}

            return Mock(
                find=Mock(side_effect=find),
                bulk_write=Mock(side_effect=bulk_write),
                update_one=Mock(side_effect=update_one),
                find_one=Mock(side_effect=lambda query: rows.get(query["_id"])),
            )

        async def post(url, *, json, headers, **_options):
            self.assertNotIn("Authorization", headers)
            query, variables = json["query"], json.get("variables", {})
            if "recommendations(mediaId" in query:
                data = {
                    f"page_{index}": {
                        # Five per seed, the minimum for a named slot row.
                        "recommendations": [
                            {"rating": 8, "mediaRecommendation": media(100 + aid + 1000 * extra)}
                            for extra in range(5)
                        ]
                    }
                    for index, aid in enumerate(variables.values())
                }
            elif "id_in" in query:
                data = {"Page": {"media": [media(aid) for aid in variables["ids"]]}}
            elif "Studio(id" in query:
                data = {"Studio": {"media": {"nodes": [media(301)]}}}
            elif "current: Page" in query:
                data = {"current": {"media": [media(303)]}, "last": {"media": [media(304)]}}
            else:
                data = {"Page": {"media": [media(305)]}}
            return httpx.Response(200, json={"data": data}, request=httpx.Request("POST", url))

        history = {
            str(aid): {"anilist_id": str(aid), "title": f"Series {aid}", "status": "completed", "rating": 9}
            for aid in (1, 2)
        }
        client = Mock(post=AsyncMock(side_effect=post))
        with (
            patch.object(candidates, "bulk_resolve_to_kitsu", AsyncMock(return_value={})),
            patch.object(shared_cache, "anime_features", mongo_collection()),
            patch.object(shared_cache, "anime_recs", mongo_collection()),
            patch.object(shared_cache, "discovery", mongo_collection()),
            patch.object(shared_cache, "_claim_attempt", return_value=None),
            patch.object(anilist, "get_client", return_value=client),
        ):
            # The two recent seasons are separate paged queries, so a cold rebuild makes one more request.
            for expected in (9, 0):
                budget = shared_cache.AniListBudget()
                token = anilist.recommendation_attempt_budget.set(budget)
                try:
                    result = await slot_rows.prepare_seed_recommendations(
                        {},
                        history,
                        (set(), {"1", "2"}, set(), set()),
                        [],
                        [],
                    )
                finally:
                    anilist.recommendation_attempt_budget.reset(token)
                self.assertEqual(budget.attempts, expected)
                self.assertEqual(len(result.slot_candidates), 2)
                self.assertEqual(result.slot_candidates[0]["items"][0]["description"], "Synopsis")
                self.assertTrue(result.top_rows)
                self.assertTrue(result.discovered)

    def test_preferences_changed_during_rebuild_make_snapshot_stale(self):
        user = {"recommendations_filter_watched": True}
        cached = {
            "schema_version": cache.CACHE_SCHEMA_VERSION,
            "last_updated": datetime.now(UTC),
            "settings_signature": cache.recommendation_signature(user),
        }
        self.assertTrue(cache.is_fresh(cached, signature=cache.recommendation_signature(user)))
        self.assertFalse(
            cache.is_fresh(
                cached,
                signature=cache.recommendation_signature(
                    {
                        "recommendations_filter_watched": False,
                    }
                ),
            )
        )
        self.assertFalse(cache.is_fresh({"last_updated": cached["last_updated"]}))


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


class CleanupTest(unittest.IsolatedAsyncioTestCase):
    async def test_summary_contains_counts_without_full_uid(self):
        uid = "very_private_user_id"
        with (
            patch.object(cache, "get_user", return_value={"uid": uid, "enable_recommendations": True}),
            patch.object(cache, "claim_write_lease", return_value="owner"),
            patch.object(cache, "release_write_lease"),
            patch(
                "app.services.recommendations.engine._update_recommendations_cache_impl",
                AsyncMock(return_value={"anisync_rec": 2}),
            ),
            self.assertLogs("anisync.recs", "INFO") as log,
        ):
            await cache.update_recommendations_cache(uid)
        self.assertEqual(len(log.output), 1)
        self.assertNotIn(uid, log.output[0])
        self.assertIn("AniList_attempts=0", log.output[0])
        self.assertIn("'anisync_rec': 2", log.output[0])

    def test_cleanup_retains_legacy_liked_until_assignment(self):
        with (
            patch.object(slots, "recommendations_cache_collection") as collection,
            patch.object(slots, "publish_recommendations", return_value=True) as publish,
        ):
            collection.find_one.side_effect = [
                {"liked_items": [{"description": "Old reason  \n\nSynopsis"}]},
                {"liked_items": [], "slots_ever_assigned": True},
            ]
            self.assertTrue(slots.publish_slot_snapshot("uid", "owner", {}, {}, [], []))
            first = publish.call_args
            self.assertNotIn("liked_items", first.kwargs["remove_fields"])
            self.assertEqual(first.args[2]["liked_items"], [{"description": "Synopsis"}])
            self.assertTrue(slots.publish_slot_snapshot("uid", "owner", {}, {}, [], []))
            second = publish.call_args
            self.assertIn("liked_items", second.kwargs["remove_fields"])
            self.assertIn("genre_1_items", second.kwargs["remove_fields"])
