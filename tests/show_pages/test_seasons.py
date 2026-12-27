import tests  # noqa: F401  isort: skip

import unittest

from app.routes.meta.stremio import _match_tvdb_episode, detect_anime_season, is_root_tvdb_entry, map_kitsu_to_stremio


def cin(*season_dates):
    """Cinemeta videos with one Episode 1 per (season, date)."""
    return [{"season": s, "episode": 1, "released": f"{d}T00:00:00.000Z"} for s, d in season_dates]


SXF = cin((1, "2022-04-09"), (2, "2023-10-07"), (3, "2025-10-04"))


class TestDetectAnimeSeason(unittest.TestCase):
    def test_anizp_season_wins(self):
        self.assertEqual(detect_anime_season("X", {}, {"1": {"seasonNumber": 4}}, SXF, "2022-04-09"), 4)

    def test_single_letter_x_is_not_season_10(self):
        self.assertEqual(detect_anime_season("SPY x FAMILY", {}, None, SXF, "2022-04-09"), 1)
        self.assertEqual(detect_anime_season("Hunter x Hunter (2011)", {}, None, cin((1, "2011-10-01")), "2011-10-02"), 1)

    def test_title_number_must_match_premiere(self):
        # "Kaiju No. 8" is season 1, not season 8
        self.assertEqual(detect_anime_season("Kaiju No. 8", {}, None, cin((1, "2024-04-13"), (2, "2025-07-19")), "2024-04-13"), 1)

    def test_part_2_is_not_season_2(self):
        # SPY x FAMILY Part 2 is the second cour of Cinemeta season 1: no season premiere matches
        self.assertIsNone(detect_anime_season("SPY x FAMILY Part 2", {}, None, SXF, "2022-10-01"))

    def test_title_season_confirmed_by_date(self):
        self.assertEqual(detect_anime_season("Jujutsu Kaisen Season 2", {}, None, cin((1, "2020-10-03"), (2, "2023-07-05")), "2023-07-06"), 2)
        self.assertEqual(detect_anime_season("Mob Psycho 100 II", {}, None, cin((1, "2016-07-11"), (2, "2019-01-06")), "2019-01-07"), 2)

    def test_nearest_premiere_without_title_marker(self):
        self.assertEqual(
            detect_anime_season("Kimetsu no Yaiba: Yuukaku-hen", {}, None, cin((1, "2019-04-06"), (2, "2021-10-10"), (3, "2021-12-05")), "2021-12-05"),
            3,
        )

    def test_title_fallback_without_cinemeta(self):
        self.assertEqual(detect_anime_season("Kusuriya no Hitorigoto 3rd Season", {}, None, [], "2026-10-02"), 3)
        self.assertIsNone(detect_anime_season("Sousou no Frieren", {}, None, [], "2023-09-29"))


class TestReleasedValue(unittest.TestCase):
    def test_cinemeta_timestamp_is_preserved(self):
        kitsu = {"data": {"id": "1", "attributes": {"canonicalTitle": "Show", "subtype": "TV", "startDate": "2024-01-05", "episodeCount": 1}}}
        cm = {"videos": [{"season": 1, "episode": 1, "released": "2024-01-05T15:30:00.000Z"}]}
        meta = map_kitsu_to_stremio(kitsu, "kitsu:1", cinemeta_data=cm)
        self.assertEqual(meta["videos"][0]["released"], "2024-01-05T15:30:00.000Z")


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


S1 = {(1, n): {"id": 100 + n, "name": f"Episode {n} FR", "aired": f"2024-01-{n:02d}"} for n in range(1, 13)}


def match(anizp_ep, n, **kw):
    kw.setdefault("allow_season_one_fallback", True)
    kw.setdefault("episode_airdate", f"2024-01-{n:02d}")
    return _match_tvdb_episode(anizp_ep, n, None, False, {}, S1, {}, **kw)


class TestSeasonOneFallback(unittest.TestCase):
    def test_bare_anizip_episode_matches_season_one_by_number_and_date(self):
        self.assertEqual(match({}, 3)["id"], 103)

    def test_not_used_when_series_check_failed(self):
        self.assertIsNone(match({}, 3, allow_season_one_fallback=False))

    def test_airdate_mismatch_rejected(self):
        self.assertIsNone(match({}, 3, episode_airdate="2024-03-20"))

    def test_one_day_timezone_drift_allowed(self):
        self.assertEqual(match({}, 3, episode_airdate="2024-01-04")["id"], 103)

    def test_explicit_tvdb_id_is_never_overridden(self):
        self.assertIsNone(match({"tvdbId": 999999}, 3))

    def test_explicit_season_number_disables_guess(self):
        self.assertIsNone(match({"seasonNumber": 2}, 3))

    def test_sequel_never_guesses(self):
        self.assertIsNone(_match_tvdb_episode({}, 3, None, True, {}, S1, {},
                                              allow_season_one_fallback=True, episode_airdate="2024-01-03"))


class TestRootTvdbEntry(unittest.TestCase):
    def test_first_season_start_is_root(self):
        eps = {"1": {"seasonNumber": 1, "episodeNumber": 1}, "2": {"seasonNumber": 1, "episodeNumber": 2}}
        self.assertTrue(is_root_tvdb_entry("tv", eps, {}))

    def test_later_season_is_not_root(self):
        # Bleach TYBW Part 2 starts at TVDB S17E14
        eps = {"1": {"seasonNumber": 17, "episodeNumber": 14}}
        self.assertFalse(is_root_tvdb_entry("tv", eps, {}))

    def test_split_cour_inside_season_one_is_not_root(self):
        eps = {"1": {"seasonNumber": 1, "episodeNumber": 13}}
        self.assertFalse(is_root_tvdb_entry("tv", eps, {}))

    def test_movie_is_root(self):
        self.assertTrue(is_root_tvdb_entry("movie", {}, {}))

    def test_sequel_title_without_anizp_seasons_is_not_root(self):
        attrs = {"canonicalTitle": "Shingeki no Kyojin Season 3", "titles": {"en": "Attack on Titan Season 3"}}
        self.assertFalse(is_root_tvdb_entry("tv", {}, attrs))
