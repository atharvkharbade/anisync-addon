import tests  # noqa: F401  isort: skip

import unittest
from unittest.mock import patch

from app.services.recommendations.cache import DESCRIPTION_SCHEMA_VERSION, get_cached_recommendations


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
