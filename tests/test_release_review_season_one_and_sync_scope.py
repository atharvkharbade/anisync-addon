"""Release review: season-one episode fallback and tracker-scoped cache updates after sync."""
import tests  # noqa: F401  isort: skip

import secrets
import unittest

from app.routes.meta.stremio import _match_tvdb_episode
from app.services.db import db
from app.services.db.watchlist import update_user_watchlist_cache_progress

S1 = {(1, n): {"id": 100 + n, "name": f"Episode {n} FR", "aired": f"2024-01-{n:02d}"} for n in range(1, 13)}


def match(anizp_ep, n, **kw):
    kw.setdefault("allow_season_one_fallback", True)
    kw.setdefault("episode_airdate", f"2024-01-{n:02d}")
    return _match_tvdb_episode(anizp_ep, n, None, False, {}, S1, {}, **kw)


class TestSeasonOneFallback(unittest.TestCase):
    def test_bare_anizip_episode_matches_season_one_by_number_and_date(self):
        self.assertEqual(match({}, 3)["id"], 103)

    def test_not_used_when_series_check_failed(self):
        self.assertIsNone(match({}, 3, allow_season_one_fallback=False))

    def test_airdate_mismatch_rejected(self):
        self.assertIsNone(match({}, 3, episode_airdate="2024-03-20"))

    def test_one_day_timezone_drift_allowed(self):
        self.assertEqual(match({}, 3, episode_airdate="2024-01-04")["id"], 103)

    def test_explicit_tvdb_id_is_never_overridden(self):
        self.assertIsNone(match({"tvdbId": 999999}, 3))

    def test_explicit_season_number_disables_guess(self):
        self.assertIsNone(match({"seasonNumber": 2}, 3))

    def test_sequel_never_guesses(self):
        self.assertIsNone(_match_tvdb_episode({}, 3, None, True, {}, S1, {},
                                              allow_season_one_fallback=True, episode_airdate="2024-01-03"))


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


if __name__ == "__main__":
    unittest.main()
