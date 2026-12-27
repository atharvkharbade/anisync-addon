import tests  # noqa: F401  isort: skip

import unittest
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock, patch

import httpx

from app.api import anilist
from app.services.recommendations import cache, shared_cache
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
