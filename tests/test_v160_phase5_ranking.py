import tests  # noqa: F401  isort: skip

import unittest
from collections import Counter
from datetime import UTC, datetime

from app.services.recommendations.filters import matches_filters
from app.services.recommendations.pipeline.candidates import community_candidates, franchise_groups
from app.services.recommendations.pipeline.top_picks import bayesian_score, diverse_top_picks, rank_top_picks, seasons


class RankingTest(unittest.TestCase):
    def test_bayesian_score_and_overlapping_taste(self):
        self.assertEqual(bayesian_score({}), 0.7)
        self.assertAlmostEqual(bayesian_score({"averageScore": 90, "popularity": 5000}), 0.8)
        fantasy = {"id": "anilist:1", "anilist_id": "1"}
        comedy = {"id": "anilist:2", "anilist_id": "2"}
        features = {
            1: {"genres": ["Fantasy"], "averageScore": 75, "popularity": 1000},
            2: {"genres": ["Comedy"], "averageScore": 90, "popularity": 10000},
        }
        self.assertEqual(
            rank_top_picks([[comedy, fantasy]], [], features, {("genre", "Fantasy"): 1})[0]["id"],
            fantasy["id"],
        )

    def test_final_diversity_and_seasonal_quota(self):
        items = [
            {
                "id": f"anilist:{index}",
                "genres": ["Comedy" if index % 2 else "Drama"],
                "franchise": index // 3,
                "studios": [str(index // 5)],
                "seasonal": index < 12,
            }
            for index in range(75)
        ]
        result = diverse_top_picks(items, [])
        self.assertEqual(len(result), 30)
        self.assertEqual(sum(item["seasonal"] for item in result), 5)
        self.assertLessEqual(max(Counter(item["genres"][0] for item in result).values()), 15)
        self.assertLessEqual(max(Counter(item["franchise"] for item in result).values()), 2)
        self.assertLessEqual(max(Counter(item["studios"][0] for item in result).values()), 3)
        self.assertEqual(seasons(datetime(2026, 1, 1, tzinfo=UTC)), ((2026, "WINTER"), (2025, "FALL")))

    def test_padding_cannot_bypass_filters_and_watched_can_be_disabled(self):
        item = {
            "id": "anilist:12",
            "name": "Fixture",
            "anilist_id": "12",
            "year": 2024,
            "genres": ["Drama"],
            "adult_known": True,
            "is_adult": False,
        }
        watched = (set(), {"12"}, set(), set())
        self.assertFalse(matches_filters(item, {}, watched, strict_metadata=True))
        self.assertTrue(matches_filters(item, {"recommendations_filter_watched": False}, watched, strict_metadata=True))
        self.assertFalse(matches_filters(item, {"rec_excluded_series_genres": ["Drama"]}, strict_metadata=True))
        self.assertFalse(matches_filters({**item, "is_adult": True}, {}, strict_metadata=True))

    def test_connected_franchises_and_provider_votes(self):
        features = {
            1: {"relations": {"edges": [{"relationType": "SEQUEL", "node": {"id": 2, "type": "ANIME"}}]}},
            2: {"relations": {"edges": [{"relationType": "SUMMARY", "node": {"id": 3, "type": "ANIME"}}]}},
        }
        self.assertEqual(franchise_groups(features), {1: 1, 2: 1, 3: 1})
        rows = community_candidates(
            [{"rating": 100, "mediaRecommendation": {"id": 1}}, {"rating": -2, "mediaRecommendation": {"id": 2}}],
            [{"num_recommendations": 2, "node": {"id": 3}}],
        )
        self.assertEqual([item["votes"] for item in rows], [1, 0, 1])
