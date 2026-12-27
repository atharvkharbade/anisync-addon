import tests  # noqa: F401  isort: skip

import unittest
from app.routes.catalog.sorting.sorter import sort_watchlist_items


class TestSearchSorting(unittest.TestCase):
    def setUp(self):
        self.bleach_items = [
            {
                "id": "kitsu:244",
                "name": "Bleach",
                "year": 2004,
                "release_date": "2004-10-05",
                "date_val": 20041005,
                "score": 7.7,
            },
            {
                "id": "kitsu:1515",
                "name": "Bleach the Movie: Memories of Nobody",
                "year": 2006,
                "release_date": "2006-12-16",
                "date_val": 20061216,
                "score": 7.4,
            },
            {
                "id": "kitsu:43078",
                "name": "BLEACH: Thousand-Year Blood War",
                "year": 2022,
                "release_date": "2022-10-10",
                "date_val": 20221010,
                "score": 8.4,
            },
            {
                "id": "kitsu:46903",
                "name": "BLEACH: Thousand-Year Blood War Part 2 - The Separation",
                "year": 2023,
                "release_date": "2023-07-08",
                "date_val": 20230708,
                "score": 8.3,
            },
            {
                "id": "kitsu:48015",
                "name": "BLEACH: Thousand-Year Blood War Part 3 - The Conflict",
                "year": 2024,
                "release_date": "2024-10-05",
                "date_val": 20241005,
                "score": 8.6,
            },
            {
                "id": "kitsu:49444",
                "name": "BLEACH: Thousand-Year Blood War Part 4 - The Calamity",
                "year": 2026,
                "release_date": "2026-07-25",
                "date_val": 20260725,
                "score": 8.6,
            },
        ]

    def test_bleach_release_date_desc(self):
        sorted_items = sort_watchlist_items(
            self.bleach_items,
            sort_by="release_date",
            sort_order="desc",
            tracker_type="stremio",
        )
        # Part 4 (2026) and Part 3 (2024) must be at the very top
        self.assertEqual(sorted_items[0]["name"], "BLEACH: Thousand-Year Blood War Part 4 - The Calamity")
        self.assertEqual(sorted_items[1]["name"], "BLEACH: Thousand-Year Blood War Part 3 - The Conflict")
        self.assertEqual(sorted_items[2]["name"], "BLEACH: Thousand-Year Blood War Part 2 - The Separation")
        self.assertEqual(sorted_items[3]["name"], "BLEACH: Thousand-Year Blood War")
        # 2004 Bleach must be at the bottom
        self.assertEqual(sorted_items[-1]["name"], "Bleach")

    def test_bleach_release_date_asc(self):
        sorted_items = sort_watchlist_items(
            self.bleach_items,
            sort_by="release_date",
            sort_order="asc",
            tracker_type="stremio",
        )
        # 2004 Bleach must be at the top
        self.assertEqual(sorted_items[0]["name"], "Bleach")
        # Part 4 (2026) must be at the bottom
        self.assertEqual(sorted_items[-1]["name"], "BLEACH: Thousand-Year Blood War Part 4 - The Calamity")

    def test_bleach_score_desc(self):
        sorted_items = sort_watchlist_items(
            self.bleach_items,
            sort_by="score",
            sort_order="desc",
            tracker_type="stremio",
        )
        # Part 3 and Part 4 have highest score 8.6
        self.assertIn(sorted_items[0]["name"], [
            "BLEACH: Thousand-Year Blood War Part 3 - The Conflict",
            "BLEACH: Thousand-Year Blood War Part 4 - The Calamity",
        ])
        # Lowest score is 7.4
        self.assertEqual(sorted_items[-1]["name"], "Bleach the Movie: Memories of Nobody")


if __name__ == "__main__":
    unittest.main()
