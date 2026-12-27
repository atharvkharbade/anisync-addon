import tests  # noqa: F401  isort: skip

import unittest
from unittest.mock import patch
from app.routes.catalog.formatting import format_catalog_metas

class TestRound2Item5HtmlEntities(unittest.TestCase):
    @patch("app.lib.meta_providers.enrich_catalog_metas_artwork")
    @patch("app.services.poster.get_poster_url")
    def test_unescape_html_entities_in_catalog_metas(self, mock_poster_url, mock_enrich):
        mock_poster_url.return_value = "https://example.com/poster.jpg"

        raw_metas = [
            {
                "id": "kitsu:1",
                "name": "Fate&#039;s Journey &amp; Adventure",
                "description": "&quot;Hello&quot; &amp; &lt;World&gt;",
                "poster": "https://example.com/poster.jpg",
            },
            {
                "id": "kitsu:2",
                "name": "Clean Anime Title",
                "description": "Standard synopsis without entities.",
                "poster": "https://example.com/poster2.jpg",
            },
        ]

        formatted = format_catalog_metas(raw_metas, user={}, catalog_type="series", catalog_id="schedule")
        self.assertEqual(formatted[0]["name"], "Fate's Journey & Adventure")
        self.assertEqual(formatted[0]["description"], '"Hello" & <World>')
        self.assertEqual(formatted[1]["name"], "Clean Anime Title")
        self.assertEqual(formatted[1]["description"], "Standard synopsis without entities.")

if __name__ == "__main__":
    unittest.main()
