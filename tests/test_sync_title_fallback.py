import tests  # noqa: F401  isort: skip

import unittest
from unittest.mock import MagicMock, patch

import app.routes.catalog.formatting  # noqa: F401  (imported before db is patched)
from app.services.progress_sync import ResolvedIds, _cached_title


def _db(airing=None, kitsu=None, meta=None):
    found = {"anilist_airing_cache": airing, "anilist_meta_cache": meta, "kitsu_meta_cache": kitsu}
    cols = {}
    for name, doc in found.items():
        cols[name] = MagicMock()
        cols[name].find_one.return_value = doc
    db = MagicMock()
    db.get_collection.side_effect = cols.__getitem__
    return db


class SyncTitleFallbackTests(unittest.TestCase):
    def test_uses_anilist_cache_in_title_language(self):
        airing = {"title": {"english": "Cowboy Bebop", "romaji": "Kaubōi Bibappu", "userPreferred": "Cowboy Bebop"}}
        with patch("app.services.db.db", _db(airing=airing)):
            title = _cached_title(ResolvedIds("1", "1", "1", None), {"title_language": "english"})
        self.assertEqual(title, "Cowboy Bebop")

    def test_falls_back_to_kitsu_cache(self):
        kitsu = {"data": {"data": {"attributes": {"canonicalTitle": "Cowboy Bebop", "titles": {"en": "Cowboy Bebop"}}}}}
        with patch("app.services.db.db", _db(kitsu=kitsu)):
            title = _cached_title(ResolvedIds("1", None, None, None), {"title_language": "english"})
        self.assertEqual(title, "Cowboy Bebop")

    def test_reads_flat_kitsu_cache_shape(self):
        kitsu = {"data": {"attributes": {"canonicalTitle": "Cowboy Bebop"}}}
        with patch("app.services.db.db", _db(kitsu=kitsu)):
            self.assertEqual(_cached_title(ResolvedIds("1", None, None, None), {}), "Cowboy Bebop")

    def test_none_when_nothing_cached(self):
        with patch("app.services.db.db", _db()):
            self.assertIsNone(_cached_title(ResolvedIds("1", "1", "1", None), {}))


class RecordedTitleTests(unittest.TestCase):
    def _record(self, cached, tracker_title):
        from app.services import progress_sync
        from app.services.sync_result import TrackerResult
        result = MagicMock(spec=TrackerResult, status="ok", reason="", title=tracker_title)
        with patch.object(progress_sync, "_cached_title", return_value=cached), \
                patch("app.services.db.update_user_fields") as update, \
                patch("app.services.db.users_collection"):
            progress_sync.record_sync_results({"uid": "1"}, ResolvedIds("1", None, None, "9"), 23, {"simkl": result}, source="library")
        return update.call_args.args[1]["last_sync.simkl.last_ok_title"]

    def test_prefers_anisync_title_over_the_trackers_name(self):
        self.assertEqual(self._record("Jujutsu Kaisen 2nd Season", "JUJUTSU KAISEN Season 2"), "Jujutsu Kaisen 2nd Season")

    def test_falls_back_to_the_trackers_name(self):
        self.assertEqual(self._record(None, "JUJUTSU KAISEN Season 2"), "JUJUTSU KAISEN Season 2")


if __name__ == "__main__":
    unittest.main()
