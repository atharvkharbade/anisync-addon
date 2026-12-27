import tests  # noqa: F401  isort: skip

import unittest
from app.routes.meta.stremio import map_kitsu_to_stremio

class TestRound2Item6ReleaseInfo(unittest.TestCase):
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

if __name__ == "__main__":
    unittest.main()
