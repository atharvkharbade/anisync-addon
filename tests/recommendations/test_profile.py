import tests  # noqa: F401  isort: skip

import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from app.services.recommendations.cache import DESCRIPTION_SCHEMA_VERSION, get_cached_recommendations
from app.services.recommendations.profile import build_profile, item_weight, profile_score, sample_history, top_features


class ProfileTest(unittest.TestCase):
    now = datetime(2026, 1, 1, tzinfo=UTC)

    def test_weight_curve_recency_and_drops(self):
        show = {"status": "completed", "rating": 10, "updated_at": self.now - timedelta(days=90)}
        self.assertAlmostEqual(item_weight(show, self.now), 1.5)
        self.assertAlmostEqual(item_weight({**show, "repeat": 2}, self.now), 2)
        self.assertLess(item_weight({**show, "status": "dropped", "rating": 1, "progress": 3}, self.now), 0)
        self.assertEqual(item_weight({**show, "status": "dropped", "progress": 2}, self.now), 0)
        self.assertEqual(item_weight({"status": "watching"}, self.now), 0.4)

    def test_signed_normalization_and_spoiler_tags(self):
        watched = [
            {"anilist_id": "1", "status": "completed", "rating": 10},
            {"anilist_id": "2", "status": "completed", "rating": 1},
        ]
        features = {
            1: {"genres": ["Fantasy"], "tags": [{"name": "Secret", "rank": 100, "isMediaSpoiler": True}]},
            2: {"genres": ["Horror"]},
        }
        profile = build_profile(watched, features, self.now)
        self.assertEqual(top_features(profile, "genre", 3), ["Fantasy"])
        self.assertGreater(profile_score(profile, features[1]), 0.8)
        self.assertEqual(profile_score(profile, features[2]), 0)
        self.assertEqual(top_features(profile, "tag", 1), [])

    def test_sample_bound_and_nsfw(self):
        rows = [{"status": "completed", "rating": 10, "is_adult": True}] + [{"status": "watching"}] * 210
        self.assertEqual(len(sample_history(rows, self.now)), 200)
        self.assertTrue(all(not row.get("is_adult") for row in sample_history(rows, self.now)))


class DescriptionTest(unittest.TestCase):
    def test_legacy_read_preserves_synopsis_and_removes_reason_only(self):
        old = {
            "rec_items": [
                {"description": "A reason  \n\nFirst paragraph.\n\nSecond paragraph."},
                {"description": "Inspired by your favorites."},
                {"description": "Unstructured legacy reason."},
                {"description": "Old reason  \n\nInspired by real events, a child sets out."},
                {"description": "Popular community recommendation.  \n\nPopular trending anime you might enjoy."},
            ]
        }
        with patch("app.services.recommendations.cache.recommendations_cache_collection") as collection:
            collection.find_one.return_value = old
            result = get_cached_recommendations("uid")
        self.assertEqual(
            [item["description"] for item in result["rec_items"]],
            ["First paragraph.\n\nSecond paragraph.", "", "", "Inspired by real events, a child sets out.", ""],
        )
        self.assertEqual(old["rec_items"][1]["description"], "Inspired by your favorites.")

    def test_current_schema_preserves_paragraphs(self):
        current = {"schema_version": DESCRIPTION_SCHEMA_VERSION, "rec_items": [{"description": "A  \n\nB"}]}
        with patch("app.services.recommendations.cache.recommendations_cache_collection") as collection:
            collection.find_one.return_value = current
            self.assertEqual(get_cached_recommendations("uid"), current)
