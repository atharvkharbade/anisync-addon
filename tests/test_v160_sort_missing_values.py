import tests  # noqa: F401  isort: skip

import unittest

from app.routes.catalog.sorting.sorter import sort_watchlist_items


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


if __name__ == "__main__":
    unittest.main()
