import tests  # noqa: F401  isort: skip

import unittest

from app.routes.catalog import get_catalog_sorting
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


def mal(title, score=0, airing=None, updated=None):
    node = {"id": hash(title) % 10000, "title": title, "mean": score, "alternative_titles": {"en": title},
            "my_list_status": {"updated_at": updated or ""}}
    return {"node": node, "list_status": {}, "airing_at": airing}


def kitsu(title, year, updated=None):
    return {"kitsu_id": str(hash(title) % 10000), "updatedAt": updated,
            "anime": {"canonicalTitle": title, "titles": {"en": title}, "startDate": f"{year}-01-01" if year else None}}


def names(items):
    return [i["node"]["title"] for i in items]


class TestSortMissingValues(unittest.TestCase):
    def test_nothing_airing_uses_default_order_both_ways(self):
        items = [mal("Attack on Titan", updated="2026-01-01T00:00:00+00:00"),
                 mal("Zom 100", updated="2026-03-01T00:00:00+00:00"),
                 mal("Kill la Kill", updated="2026-02-01T00:00:00+00:00")]
        for order in ("desc", "asc"):
            self.assertEqual(names(sort_watchlist_items(items, "airing_date", order, "mal")),
                             ["Zom 100", "Kill la Kill", "Attack on Titan"])

    def test_items_with_values_sort_and_missing_stay_last_in_order(self):
        items = [mal("Zeta", airing=None), mal("Beta", airing=200), mal("Alpha", airing=None), mal("Gamma", airing=100)]
        self.assertEqual(names(sort_watchlist_items(items, "airing_date", "asc", "mal")), ["Gamma", "Beta", "Alpha", "Zeta"])
        self.assertEqual(names(sort_watchlist_items(items, "airing_date", "desc", "mal")), ["Beta", "Gamma", "Alpha", "Zeta"])

    def test_kitsu_missing_values_keep_order(self):
        items = [kitsu("Alpha", None, "2026-01-01T00:00:00Z"), kitsu("Beta", 2020), kitsu("Zeta", None, "2026-05-01T00:00:00Z"),
                 kitsu("Gamma", 2010)]
        for order, first in (("desc", ["Beta", "Gamma"]), ("asc", ["Gamma", "Beta"])):
            out = [i["anime"]["canonicalTitle"] for i in sort_watchlist_items(items, "release_date", order, "kitsu")]
            self.assertEqual(out, first + ["Zeta", "Alpha"])


class TestUrlSorting(unittest.IsolatedAsyncioTestCase):

    def test_get_catalog_sorting_url_filters(self):
        """get_catalog_sorting honors url_filters."""
        user = {"catalog_configs": {}}
        url_filters = {"sort_by": "release_date", "sort_order": "asc"}
        
        is_custom, sort_by, sort_order = get_catalog_sorting(
            user, "anisync_trending", "watching", url_filters=url_filters
        )
        self.assertTrue(is_custom)
        self.assertEqual(sort_by, "release_date")
        self.assertEqual(sort_order, "asc")

    def test_get_catalog_sorting_url_filters_default_fallback(self):
        """Verify that if url_filters has sort_by='default', it falls back to DB configs."""
        user = {
            "catalog_configs": {
                "anisync_trending": {"sort_by": "score", "sort_order": "desc"}
            }
        }
        url_filters = {"sort_by": "default"}
        is_custom, sort_by, sort_order = get_catalog_sorting(
            user, "anisync_trending", "watching", url_filters=url_filters
        )
        self.assertTrue(is_custom)
        self.assertEqual(sort_by, "score")
        self.assertEqual(sort_order, "desc")


class TestSortTitlesAndTies(unittest.TestCase):

    # ----------------------------------------------------------------------
    # 4. TITLE SORTING LOCALIZATION (ENGLISH / ROMAJI / JAPANESE)
    # ----------------------------------------------------------------------
    def test_sorter_mal_title_localization(self):
        items = [
            {
                "node": {
                    "id": 1,
                    "title": "Shingeki no Kyojin",  # romaji canonical
                    "alternative_titles": {
                        "en": "Attack on Titan",
                        "ja": "進撃の巨人",
                    }
                }
            },
            {
                "node": {
                    "id": 2,
                    "title": "Boku no Hero Academia",
                    "alternative_titles": {
                        "en": "My Hero Academia",
                        "ja": "僕のヒーローアカデミア",
                    }
                }
            }
        ]

        # English sort: Attack on Titan (A) should precede My Hero Academia (M)
        sorted_en = sort_watchlist_items(items, "title", "asc", "mal", title_lang="english")
        self.assertEqual(sorted_en[0]["node"]["alternative_titles"]["en"], "Attack on Titan")
        self.assertEqual(sorted_en[1]["node"]["alternative_titles"]["en"], "My Hero Academia")

        # Romaji sort: Boku no Hero Academia (B) should precede Shingeki no Kyojin (S)
        sorted_ro = sort_watchlist_items(items, "title", "asc", "mal", title_lang="romaji")
        self.assertEqual(sorted_ro[0]["node"]["title"], "Boku no Hero Academia")
        self.assertEqual(sorted_ro[1]["node"]["title"], "Shingeki no Kyojin")

    def test_sorter_anilist_title_localization(self):
        items = [
            {
                "media": {
                    "id": 1,
                    "title": {
                        "english": "Attack on Titan",
                        "romaji": "Shingeki no Kyojin",
                        "native": "進撃の巨人",
                    }
                }
            },
            {
                "media": {
                    "id": 2,
                    "title": {
                        "english": "My Hero Academia",
                        "romaji": "Boku no Hero Academia",
                        "native": "僕のヒーローアカデミア",
                    }
                }
            }
        ]

        # English: A before M
        sorted_en = sort_watchlist_items(items, "title", "asc", "anilist", title_lang="english")
        self.assertEqual(sorted_en[0]["media"]["title"]["english"], "Attack on Titan")

        # Romaji: B before S
        sorted_ro = sort_watchlist_items(items, "title", "asc", "anilist", title_lang="romaji")
        self.assertEqual(sorted_ro[0]["media"]["title"]["romaji"], "Boku no Hero Academia")

    def test_sorter_name_priority_when_preformatted(self):
        # Preformatted items (already have 'name' set by format_catalog_metas)
        items = [
            {"id": "kitsu:1", "name": "Zeta Gundam", "score": 8.0},
            {"id": "kitsu:2", "name": "Alpha Anime", "score": 8.0},
        ]
        sorted_items = sort_watchlist_items(items, "title", "asc", "stremio", title_lang="english")
        self.assertEqual(sorted_items[0]["name"], "Alpha Anime")
        self.assertEqual(sorted_items[1]["name"], "Zeta Gundam")

    def test_sorter_tie_breaker_respects_sort_direction(self):
        # Two items with the exact same score (8.5) but different titles
        items = [
            {"id": "kitsu:1", "name": "Bleach", "score": 8.5},
            {"id": "kitsu:2", "name": "Naruto", "score": 8.5},
        ]
        # In ASC sort, tie breaker is A-Z: Bleach before Naruto
        asc_sorted = sort_watchlist_items(items, "score", "asc", "stremio")
        self.assertEqual(asc_sorted[0]["name"], "Bleach")
        self.assertEqual(asc_sorted[1]["name"], "Naruto")

        # In DESC sort, tie breaker inverts to preserve consistent direction: Naruto before Bleach
        desc_sorted = sort_watchlist_items(items, "score", "desc", "stremio")
        self.assertEqual(desc_sorted[0]["name"], "Naruto")
        self.assertEqual(desc_sorted[1]["name"], "Bleach")
