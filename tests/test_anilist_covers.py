import tests  # noqa: F401  isort: skip

import unittest

from app.lib.anilist_covers import best_cover, hd_cover_url

BASE = "https://s4.anilist.co/file/anilistcdn/media/anime/cover/"


class AniListCoverTests(unittest.TestCase):
    def test_prefers_extra_large(self):
        cover = {"extraLarge": BASE + "large/bx1-a.png", "large": BASE + "medium/bx1-a.png"}
        self.assertEqual(best_cover(cover), BASE + "large/bx1-a.png")

    def test_upgrades_cached_medium_bx_url(self):
        self.assertEqual(hd_cover_url(BASE + "medium/bx1-a.png"), BASE + "large/bx1-a.png")
        self.assertEqual(best_cover({"large": BASE + "medium/bx1-a.png"}), BASE + "large/bx1-a.png")

    def test_keeps_old_b_covers_that_have_no_large_file(self):
        self.assertEqual(hd_cover_url(BASE + "medium/b18679-x.png"), BASE + "medium/b18679-x.png")

    def test_leaves_other_hosts_and_empty_values(self):
        mal = "https://cdn.myanimelist.net/images/anime/1/1l.jpg"
        self.assertEqual(hd_cover_url(mal), mal)
        self.assertEqual(best_cover(None), "")
        self.assertEqual(best_cover({}), "")


if __name__ == "__main__":
    unittest.main()
