import tests  # noqa: F401  isort: skip

from markupsafe import escape
import unittest
from unittest.mock import patch

import mongomock

from app.factory import create_app
from app.services.credits import CREDIT_GROUPS, PROJECT_LINKS


class AboutPageTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch("app.services.db.db", mongomock.MongoClient().db))
        self.app = create_app()

    async def test_about_lists_project_links_and_every_credit(self):
        resp = await self.app.test_client().get("/about")
        self.assertEqual(resp.status_code, 200)
        html = await resp.get_data(as_text=True)
        self.assertIn('id="credits"', html)
        for link in PROJECT_LINKS:
            self.assertIn(link["url"], html)
        for group in CREDIT_GROUPS:
            for item in group["items"]:
                self.assertIn(str(escape(item["name"])), html, item["name"])
        # Notices the providers' terms ask for
        self.assertIn("This product uses the TMDB API but is not endorsed or certified by TMDB.", html)
        self.assertIn("Metadata provided by TheTVDB.", html)
        self.assertIn("https://thetvdb.com/subscribe", html)

    async def test_credits_redirects_to_the_credits_section(self):
        resp = await self.app.test_client().get("/credits")
        self.assertEqual(resp.status_code, 301)
        self.assertEqual(resp.headers["Location"], "/about#credits")


if __name__ == "__main__":
    unittest.main()
