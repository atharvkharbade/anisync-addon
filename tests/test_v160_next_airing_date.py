import tests  # noqa: F401  isort: skip

import unittest

from app.services import show_details


class TestNextAiringDate(unittest.TestCase):
    def test_next_episode_beyond_first_schedule_page_gets_its_date(self):
        schedule = {"nodes": [{"episode": n, "airingAt": 1_000_000 + n} for n in range(1, 51)]}
        aired = show_details._airing_times(schedule, {"episode": 1181, "airingAt": 1798985760})
        self.assertEqual(aired["1181"], 1798985760)
        self.assertEqual(aired["1"], 1_000_001)
        self.assertEqual(len(aired), 51)

    def test_missing_or_bad_next_episode_is_ignored(self):
        self.assertEqual(show_details._airing_times(None, None), {})
        self.assertEqual(show_details._airing_times({"nodes": []}, {"episode": None, "airingAt": 5}), {})
        self.assertEqual(show_details._airing_times({"nodes": []}, {"episode": 3, "airingAt": 0}), {})

    def test_parsed_show_details_include_next_episode(self):
        media = {
            "status": "RELEASING",
            "airingSchedule": {"nodes": [{"episode": 1123, "airingAt": 1743854400}]},
            "nextAiringEpisode": {"episode": 1181, "airingAt": 1798985760},
        }
        parsed = show_details._parse_anilist_media(media)
        self.assertEqual(parsed["aired"], {"1123": 1743854400, "1181": 1798985760})

    def test_query_asks_anilist_for_next_episode(self):
        self.assertIn("nextAiringEpisode", show_details.SHOW_DETAILS_QUERY)


if __name__ == "__main__":
    unittest.main()
