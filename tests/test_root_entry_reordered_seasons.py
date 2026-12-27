"""is_root_tvdb_entry: decide from all of an entry's TVDB positions, not just episode 1."""
import tests  # noqa: F401  isort: skip

import unittest

from app.routes.meta.stremio import is_root_tvdb_entry


def eps(*positions):
    """positions: (season, episode) per regular episode in order 1..n"""
    return {str(i): {"seasonNumber": s, "episodeNumber": e} for i, (s, e) in enumerate(positions, start=1)}


class TestRootEntry(unittest.TestCase):
    def test_reordered_first_season_is_root(self):
        # Cowboy Bebop: AniZip episode 1 is TVDB S1E14, but the entry still contains S1E1
        self.assertTrue(is_root_tvdb_entry("tv", eps((1, 14), (1, 2), (1, 1), (1, 3)), {}))

    def test_plain_first_season_is_root(self):
        self.assertTrue(is_root_tvdb_entry("tv", eps(*[(1, n) for n in range(1, 13)]), {}))

    def test_prologue_filed_as_special_still_root(self):
        # Tales of Zestiria the X: episode 1 is a S0 prologue, the rest is S1E1..
        self.assertTrue(is_root_tvdb_entry("tv", eps((0, 2), *[(1, n) for n in range(1, 12)]), {}))

    def test_split_cour_part_two_is_not_root(self):
        self.assertFalse(is_root_tvdb_entry("tv", eps(*[(1, n) for n in range(13, 25)]), {}))

    def test_sequel_season_is_not_root(self):
        self.assertFalse(is_root_tvdb_entry("tv", eps(*[(2, n) for n in range(1, 13)]), {}))

    def test_bleach_tybw_part_two_is_not_root(self):
        self.assertFalse(is_root_tvdb_entry("tv", eps(*[(17, n) for n in range(14, 27)]), {}))

    def test_specials_only_entry_is_not_root(self):
        self.assertFalse(is_root_tvdb_entry("tv", eps((0, 2), (0, 3)), {}))

    def test_movie_always_root(self):
        self.assertTrue(is_root_tvdb_entry("movie", eps((5, 1)), {}))

    def test_non_numeric_keys_ignored(self):
        e = eps((1, 13), (1, 14))
        e["S1"] = {"seasonNumber": 1, "episodeNumber": 1}  # AniZip special keys are not regular episodes
        self.assertFalse(is_root_tvdb_entry("tv", e, {}))


if __name__ == "__main__":
    unittest.main()
