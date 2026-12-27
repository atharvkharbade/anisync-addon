"""Season detection for Cinemeta episode matching (app/routes/meta/stremio.py)."""

import tests  # noqa: F401  isort: skip

import unittest

from app.routes.meta.stremio import detect_anime_season, map_kitsu_to_stremio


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


if __name__ == "__main__":
    unittest.main()
