import tests  # noqa: F401  isort: skip

import unittest
from unittest.mock import MagicMock, patch

from pymongo.errors import DuplicateKeyError

from app.services.db import trending_readd as mod


class TestTrendingReadd(unittest.TestCase):
    def test_placement(self):
        self.assertEqual(
            mod.with_trending(["mal_watching", "anisync_spotlight", "anisync_seasonal", "anisync_top_airing"]),
            ["mal_watching", "anisync_spotlight", "anisync_seasonal", "anisync_trending", "anisync_top_airing"],
        )
        self.assertEqual(
            mod.with_trending(["anisync_top_airing", "mal_watching"]),
            ["anisync_trending", "anisync_top_airing", "mal_watching"],
        )

    def test_no_change(self):
        self.assertIsNone(mod.with_trending(["mal_watching", "anisync_trending", "anisync_spotlight"]))
        self.assertIsNone(mod.with_trending(["mal_watching", "anisync_rec"]))

    def test_runs_once_and_is_conditional(self):
        users = MagicMock()
        users.find.return_value = [{"_id": 1, "catalogs": ["anisync_spotlight"]}]
        users.update_one.return_value.modified_count = 1
        migrations = MagicMock()
        migrations.update_one.return_value.modified_count = 0
        with patch.object(mod, "users_collection", users), patch.object(mod, "db") as db:
            db.get_collection.return_value = migrations
            self.assertEqual(mod.run_trending_readd(), 1)
            users.update_one.assert_called_once_with(
                {"_id": 1, "catalogs": ["anisync_spotlight"]},
                {"$set": {"catalogs": ["anisync_spotlight", "anisync_trending"]}},
            )
            migrations.insert_one.side_effect = DuplicateKeyError("dup")
            self.assertEqual(mod.run_trending_readd(), 0)


if __name__ == "__main__":
    unittest.main()
