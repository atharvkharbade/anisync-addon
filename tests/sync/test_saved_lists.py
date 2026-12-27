import tests  # noqa: F401  isort: skip

import secrets
import unittest

from app.services.db import db
from app.services.db.watchlist import update_user_watchlist_cache_progress


class TestSyncScopedCacheUpdate(unittest.TestCase):
    def setUp(self):
        self.uid = "zz_scope_" + secrets.token_hex(4)
        self.col = db.get_collection("user_watchlist_cache")
        base = {"uid": self.uid, "status": "watching"}
        self.col.insert_one({**base, "tracker": "mal",
                             "data": [{"node": {"id": 4242, "num_episodes": 12, "my_list_status": {"status": "watching", "num_episodes_watched": 1}}}]})
        self.col.insert_one({**base, "tracker": "anilist",
                             "data": {"lists": [{"entries": [{"progress": 1, "media": {"id": 8484, "idMal": 4242, "episodes": 12}}]}]}})

    def tearDown(self):
        self.col.delete_many({"uid": self.uid})

    def _docs(self):
        return {d["tracker"]: d for d in self.col.find({"uid": self.uid})}

    def test_only_synced_tracker_cache_changes(self):
        before = self._docs()
        update_user_watchlist_cache_progress(self.uid, 3, mal_id="4242", anilist_id="8484", trackers={"anilist"})
        after = self._docs()
        self.assertEqual(before["mal"]["data"], after["mal"]["data"], "MAL sync was off/failed: its cache must not move")
        self.assertNotEqual(before["anilist"]["data"], after["anilist"]["data"], "AniList synced: its cache should advance")

    def test_without_trackers_everything_updates_as_before(self):
        before = self._docs()
        update_user_watchlist_cache_progress(self.uid, 3, mal_id="4242", anilist_id="8484")
        after = self._docs()
        self.assertNotEqual(before["anilist"]["data"], after["anilist"]["data"])
        self.assertNotEqual(before["mal"]["data"], after["mal"]["data"], "fixture must be one the updater really changes")
