import tests  # noqa: F401  isort: skip

import unittest

from app.routes.meta.stremio import map_kitsu_to_stremio, unescape_meta_text
from app.services import show_details


class TestUnescapeMetaText(unittest.TestCase):
    def test_description_and_episodes_decoded(self):
        meta = {
            "name": "Kaguya&#39;s Love",
            "description": "screened at Lucca Comics &amp; Games 2025",
            "videos": [{"title": "Tom &amp; Jerry", "overview": "&quot;Hi&quot; &lt;3"}, {"title": "Plain"}],
        }
        unescape_meta_text(meta)
        self.assertEqual(meta["name"], "Kaguya's Love")
        self.assertEqual(meta["description"], "screened at Lucca Comics & Games 2025")
        self.assertEqual(meta["videos"][0]["title"], "Tom & Jerry")
        self.assertEqual(meta["videos"][0]["overview"], '"Hi" <3')
        self.assertEqual(meta["videos"][1]["title"], "Plain")

    def test_non_text_and_missing_fields_untouched(self):
        meta = {"description": None, "videos": None, "releaseInfo": "2026"}
        unescape_meta_text(meta)
        self.assertEqual(meta, {"description": None, "videos": None, "releaseInfo": "2026"})
        self.assertIsNone(unescape_meta_text(None))
        self.assertEqual(unescape_meta_text("not-a-dict"), "not-a-dict")

    def test_text_without_entities_unchanged(self):
        meta = {"name": "Re:ZERO", "description": "A & B already decoded"}
        unescape_meta_text(meta)
        self.assertEqual(meta["description"], "A & B already decoded")


class TestReleaseInfo(unittest.TestCase):
    def _release(self, start, end, subtype="tv"):
        # mirrors the rule in build_stremio_meta
        info = ""
        if start:
            info = start[:4]
            if end:
                if end[:4] != start[:4]:
                    info += f"-{end[:4]}"
            elif subtype != "movie":
                info += "-"
        return info

    def test_rules(self):
        self.assertEqual(self._release("2026-04-08", "2026-09-30"), "2026")
        self.assertEqual(self._release("1998-04-03", "1999-04-24"), "1998-1999")
        self.assertEqual(self._release("1999-10-20", None), "1999-")
        self.assertEqual(self._release("2016-08-26", "2016-08-26", "movie"), "2016")
        self.assertEqual(self._release("2016-08-26", None, "movie"), "2016")


class TestReleaseInfoText(unittest.TestCase):
    def test_release_info_omitted_when_no_start_date(self):
        kitsu_data = {
            "data": {
                "id": "123",
                "attributes": {
                    "canonicalTitle": "Test Anime",
                    "subtype": "TV",
                    "synopsis": "A test synopsis.",
                    "startDate": None,
                    "endDate": None,
                },
            },
            "included": [],
        }

        meta = map_kitsu_to_stremio(kitsu_data, "kitsu:123")
        self.assertNotIn("releaseInfo", meta)

    def test_release_info_included_when_start_date_present(self):
        kitsu_data = {
            "data": {
                "id": "124",
                "attributes": {
                    "canonicalTitle": "Test Anime 2",
                    "subtype": "TV",
                    "synopsis": "A test synopsis.",
                    "startDate": "2024-04-01",
                    "endDate": "2024-06-25",
                },
            },
            "included": [],
        }

        meta = map_kitsu_to_stremio(kitsu_data, "kitsu:124")
        self.assertIn("releaseInfo", meta)
        self.assertEqual(meta["releaseInfo"], "2024")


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
