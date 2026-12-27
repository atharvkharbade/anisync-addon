import tests  # noqa: F401  isort: skip

import unittest

from app.services.recommendations.pipeline import slot_rows


class ReviewPatchTest(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
