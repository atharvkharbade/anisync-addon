import tests  # noqa: F401  isort: skip

import unittest
from unittest.mock import patch

import mongomock

from app.routes.ui.config_form import handle_configure_form

PATTERN = "https://posters.example/{imdb_id}.jpg"


class TestPosterUrlMerge(unittest.IsolatedAsyncioTestCase):
    async def _save(self, stored, form):
        users = mongomock.MongoClient().test.users
        users.insert_one({"uid": "fixture", "manifest_token": "fixture-token", "allow_legacy_uid": False,
                          "is_guest": True, **stored})
        user = users.find_one({"uid": "fixture"}, {"_id": 0})
        with (
            patch("app.routes.ui.config_form.users_collection", users),
            patch("app.routes.ui.config_form.invalidate_user_watchlist_cache"),
        ):
            await handle_configure_form(user, form)
        return users.find_one({"uid": "fixture"})

    async def test_poster_url_switches_provider_to_custom(self):
        # The dropdown is disabled while a Poster URL is set, so only the pattern is posted.
        saved = await self._save({"poster_provider": "rpdb"}, {"custom_poster_pattern": f" {PATTERN} "})
        self.assertEqual(saved["poster_provider"], "custom")
        self.assertEqual(saved["custom_poster_pattern"], PATTERN)

    async def test_clearing_poster_url_uses_dropdown(self):
        stored = {"poster_provider": "custom", "custom_poster_pattern": PATTERN}
        saved = await self._save(stored, {"poster_provider": "top_poster", "custom_poster_pattern": ""})
        self.assertEqual(saved["poster_provider"], "top_poster")
        self.assertNotIn("custom_poster_pattern", saved)
        saved = await self._save(stored, {"custom_poster_pattern": ""})
        self.assertEqual(saved["poster_provider"], "none")

    async def test_provider_values(self):
        saved = await self._save({"poster_provider": "none"}, {"poster_provider": "custom", "custom_poster_pattern": ""})
        self.assertEqual(saved["poster_provider"], "custom")
        saved = await self._save({"poster_provider": "custom"}, {"poster_provider": "none", "custom_poster_pattern": PATTERN})
        self.assertEqual(saved["poster_provider"], "none")
        self.assertEqual(saved["custom_poster_pattern"], PATTERN)
        saved = await self._save({"poster_provider": "none"}, {"poster_provider": "bogus"})
        self.assertEqual(saved["poster_provider"], "none")
        saved = await self._save({"poster_provider": "btttr"}, {"poster_provider": "btttr"})
        self.assertEqual(saved["poster_provider"], "btttr")


if __name__ == "__main__":
    unittest.main()
