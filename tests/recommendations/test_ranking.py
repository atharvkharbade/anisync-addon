import tests  # noqa: F401  isort: skip

import unittest
from collections import Counter
from datetime import UTC, datetime

from app.services.recommendations.filters import matches_filters
from app.services.recommendations.pipeline import slot_rows
from app.services.recommendations.pipeline.candidates import community_candidates, franchise_groups, prepared_items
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


class TestRowSeeds(unittest.TestCase):
    def test_specials_are_not_slot_seeds(self):
        ranked = [
            {"anilist_id": "1", "status": "completed"},
            {"anilist_id": "2", "status": "completed"},
        ]
        features = {1: {"id": 1, "format": "SPECIAL"}, 2: {"id": 2, "format": "TV"}}
        seeds = slot_rows._new_slot_seeds(ranked, features, {1: 1, 2: 2}, True)
        self.assertEqual([seed["anilist_id"] for seed in seeds], ["2"])

    def test_watched_titles_do_not_use_shortlist_places(self):
        group = [
            {"source": "anilist", "anilist_id": 5, "mal_id": None, "votes": 1.0},
            {"source": "mal", "anilist_id": None, "mal_id": 7, "votes": 0.9},
            {"source": "anilist", "anilist_id": 6, "mal_id": 8, "votes": 0.5},
        ]
        watched = ({"7"}, {"5"}, set(), set())
        self.assertEqual([row["anilist_id"] for row in slot_rows._unwatched(group, watched, True)], [6])
        self.assertEqual(len(slot_rows._unwatched(group, watched, False)), 3)


class TestTopPicksScores(unittest.TestCase):
    # ----------------------------------------------------------------------
    # 1. SCORE VS REC_VOTES SEPARATION & AVERAGE_SCORE FALLBACK
    # ----------------------------------------------------------------------
    def test_top_picks_score_rec_votes_separation(self):
        media = {"id": 200, "title": {"english": "Attack on Titan"}, "averageScore": 84, "popularity": 150000}
        rows = community_candidates([{"rating": 50, "mediaRecommendation": media}], [])
        item, = prepared_items(rows, {}, {}, {})
        self.assertEqual(item["score"], 8.4)
        self.assertEqual(item["votes"], 1)
        self.assertEqual(item["popularity"], 150000)

    def test_top_picks_mal_score_fallback(self):
        media = {"id": 200, "title": "Demo Anime", "mean": 7.6}
        rows = community_candidates([], [{"num_recommendations": 12, "node": media}])
        item, = prepared_items(rows, {}, {}, {})
        self.assertEqual(item["score"], 7.6)


class TestTopPicksVariety(unittest.IsolatedAsyncioTestCase):

    def test_diverse_top_picks_never_empties_single_genre_rows(self):
        def item(i, genre):
            return {"id": f"al:{i}", "genres": [genre], "studios": [i]}

        three_same = [item(i, "Action") for i in range(3)]
        self.assertEqual(len(diverse_top_picks(three_same, [])), 3)

        five_same = [item(i, "Action") for i in range(5)]
        self.assertEqual(len(diverse_top_picks(five_same, [])), 5)

        mixed = [item(i, "Action") for i in range(7)] + [item(10 + i, "Comedy") for i in range(3)]
        res_mixed = diverse_top_picks(mixed, [])
        self.assertEqual(len(res_mixed), 6)
        self.assertEqual(sum(1 for r in res_mixed if r["genres"][0] == "Action"), 3)
        self.assertEqual(sum(1 for r in res_mixed if r["genres"][0] == "Comedy"), 3)

        self.assertEqual(diverse_top_picks([], []), [])


_nuvio_snapshot_patches = []


def setUpModule():
    # Nuvio sync tests run without the saved watched-history copy (it lives in the database).
    from unittest.mock import patch as _patch

    for target, new in (
        ("app.services.nuvio_watched_push._load_snapshot", lambda *_a, **_k: None),
        ("app.services.nuvio_watched_push._save_snapshot", lambda *_a, **_k: None),
    ):
        patcher = _patch(target, new)
        patcher.start()
        _nuvio_snapshot_patches.append(patcher)


def tearDownModule():
    while _nuvio_snapshot_patches:
        _nuvio_snapshot_patches.pop().stop()
