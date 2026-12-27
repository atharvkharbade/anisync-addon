import tests  # noqa: F401  isort: skip

import unittest
from datetime import UTC, datetime

from app.routes.meta.stremio import _anilist_air_times, _tvdb_episode_by_air_date
from app.services.show_details import _airing_times
from app.services.tvdb import _trim_episodes


class AiringEpisodeFallbackTests(unittest.TestCase):
    def test_trim_keeps_absolute_screencap_and_air_date(self):
        [ep] = _trim_episodes([{
            "id": 1, "seasonNumber": 1, "number": 14, "name": "Runaway Senpai and You",
            "image": "/banners/v4/episode/1/screencap/a.jpg", "aired": "2026-10-13",
        }])
        self.assertEqual(ep["image"], "https://artworks.thetvdb.com/banners/v4/episode/1/screencap/a.jpg")
        self.assertEqual(ep["aired"], "2026-10-13")

    def test_trim_drops_missing_or_odd_images(self):
        [a, b] = _trim_episodes([
            {"id": 1, "seasonNumber": 1, "number": 1},
            {"id": 2, "seasonNumber": 1, "number": 2, "image": "ftp://x/y.jpg"},
        ])
        self.assertEqual((a["image"], a["aired"], b["image"]), ("", "", ""))

    def test_airing_schedule_parsing(self):
        parsed = _airing_times({"nodes": [
            {"episode": 1, "airingAt": 1797343200}, {"episode": None, "airingAt": 5}, {"episode": 2},
        ]})
        self.assertEqual(parsed, {"1": 1797343200})
        self.assertEqual(_airing_times(None), {})
        times = _anilist_air_times({"aired": parsed})
        self.assertEqual(times[1], datetime.fromtimestamp(1797343200, UTC))

    def test_air_date_match_allows_one_day_and_needs_a_unique_hit(self):
        by_se = {
            (1, 13): {"name": "Special", "aired": "2026-03-31"},
            (1, 14): {"name": "Runaway Senpai and You", "aired": "2026-10-13"},
            (1, 15): {"name": "A Distant Indigo Night", "aired": "2026-10-20"},
        }
        # AniList time in UTC can sit on the day before Japan's air date.
        hit = _tvdb_episode_by_air_date(by_se, datetime(2026, 10, 12, 15, 0, tzinfo=UTC))
        self.assertEqual(hit["name"], "Runaway Senpai and You")
        self.assertIsNone(_tvdb_episode_by_air_date(by_se, datetime(2026, 11, 30, tzinfo=UTC)))
        self.assertIsNone(_tvdb_episode_by_air_date(by_se, None))

    def test_double_episode_day_is_ambiguous(self):
        by_se = {(1, 1): {"aired": "2026-10-04"}, (1, 2): {"aired": "2026-10-04"}}
        self.assertIsNone(_tvdb_episode_by_air_date(by_se, datetime(2026, 10, 4, tzinfo=UTC)))


if __name__ == "__main__":
    unittest.main()
