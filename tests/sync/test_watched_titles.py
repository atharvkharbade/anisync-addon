import tests  # noqa: F401  isort: skip

import types
import unittest
from contextlib import nullcontext
from unittest.mock import AsyncMock, Mock, patch

import mongomock

from app.services import playback_events, watched_push
from app.services.db import watched_push_state
from app.services.recommendations import history
from app.services.watched_titles import PushResult, WatchedTitle, pending_titles, project_watched_titles


class TestTrackerInput(unittest.IsolatedAsyncioTestCase):
    async def test_tracker_loader_uses_raw_totals_and_never_fetches_playback(self):
        ids = {"mal_id": "1", "kitsu_id": "7"}
        rows = [
            history._show("Anime", [], ids, "completed", 0, episodes=13, progress=13, _tracker="mal"),
            history._show("Anime", [], ids, "watching", 0, episodes=12, progress=9, _tracker="anilist"),
            history._show(
                "Anime", [], ids, "watching", 0, episodes=12, progress=9, _tracker="kitsu",
                kitsu_attributes={"subtype": "tv", "episodeCount": 14},
            ),
        ]
        with (
            patch.object(history, "_fetch_tracker_rows", AsyncMock(return_value=(rows, history.HistoryShows()))),
            patch.object(history, "_mapping_index", return_value={}),
            patch.object(history.playback_history, "fetch", AsyncMock()) as playback,
            patch("app.services.watched_titles.db") as database,
        ):
            result = await history.fetch_tracker_shows({}, "uid")
            database.kitsu_meta_cache.find.return_value = []
            titles, deferred = project_watched_titles({}, result.values())
        playback.assert_not_awaited()
        self.assertEqual((titles[0].total, titles[0].progress, deferred), (12, 12, 0))

    async def test_projection_skips_playback_unknown_and_hidden_metadata(self):
        rows = [
            {"kitsu_id": "1", "progress": 1, "playback_only": True},
            {"kitsu_id": "2", "progress": 1},
            {"kitsu_id": "3", "progress": 1, "is_adult": True},
            {"kitsu_id": "4", "tracker_completed": True},
        ]
        with patch("app.services.watched_titles.db") as database:
            database.kitsu_meta_cache.find.return_value = [
                {"kitsu_id": "4", "data": {"data": {"attributes": {"subtype": "movie"}}}},
            ]
            titles, deferred = project_watched_titles({}, rows)
        self.assertEqual([(title.kitsu_id, title.kind) for title in titles], [("4", "movie")])
        self.assertEqual(deferred, 1)


class TestPushedState(unittest.TestCase):
    def test_automatic_range_omits_previously_confirmed_episodes(self):
        title = WatchedTitle("8", "series", 6, 12, "Anime")
        self.assertEqual(pending_titles([title], {"8": 4}), [(title, 4)])
        self.assertEqual(pending_titles([title], {"8": 6}), [])

    def test_checkpoint_keeps_previous_high_water_and_fences_consent(self):
        grant = {"_id": "uid", "link_id": "link", "watched_consent": "consent"}
        collection = Mock()
        collection.find_one.return_value = {"titles": {"8": 5}}
        with (
            patch.object(watched_push_state, "account_lock", return_value=nullcontext()),
            patch.object(watched_push_state, "grants") as grants,
            patch.object(watched_push_state, "db", {watched_push_state.COLLECTION: collection}),
        ):
            watched_push_state.checkpoint("stremio", grant, "import", {"8": 2})
        self.assertEqual(grants.return_value.find_one.call_args.args[0]["watched_consent"], "consent")
        self.assertEqual(grants.return_value.find_one.call_args.args[0]["watched_full"], "import")
        fields = collection.update_one.call_args.args[1]["$set"]
        self.assertEqual(fields["titles.8"], 5)
        self.assertEqual(fields["imported"], {"8": 2})


class TestWatchedSyncIdConflicts(unittest.IsolatedAsyncioTestCase):
    def _row(self, tracker: str, title: str, progress: int, **ids):
        row = history._show(title, (), ids, "watching", 0, progress=progress, episodes=24)
        row["_tracker"] = tracker
        return row

    def test_simkl_and_kitsu_own_id_beat_mapping_table(self):
        client = mongomock.MongoClient()
        db = client["anisync_test"]
        # Mapping table says mal=10 <-> simkl=999 and mal=20 <-> kitsu=888
        db.fribb_mappings.insert_many([
            {"mal_id": 10, "anilist_id": 100, "kitsu_id": 500, "simkl_id": 999},
            {"mal_id": 20, "anilist_id": 200, "kitsu_id": 888, "simkl_id": 777},
        ])

        # Apothecary S3 case: MAL first + Simkl reporting its own simkl_id 111 + Kitsu
        rows_simkl = [
            self._row("mal", "Apothecary Diaries S3", 10, mal_id="10"),
            self._row("simkl", "Apothecary Diaries S3", 10, mal_id="10", simkl_id="111"),
            self._row("kitsu", "Apothecary Diaries S3", 10, kitsu_id="500"),
        ]
        # Irregular S3 case: MAL first + Kitsu reporting its own kitsu_id 457
        rows_kitsu = [
            self._row("mal", "Irregular S3", 13, mal_id="20"),
            self._row("kitsu", "Irregular S3", 13, mal_id="20", kitsu_id="457"),
        ]

        merged = history.HistoryShows()
        with patch.object(history, "db", db):
            history._merge_rows(rows_simkl + rows_kitsu, merged, tracker_totals=True)

        self.assertEqual(merged.conflicts, [])
        self.assertEqual(merged["10"]["simkl_id"], "111")
        self.assertEqual(merged["10"]["progress"], 10)
        self.assertEqual(merged["20"]["kitsu_id"], "457")
        self.assertEqual(merged["20"]["progress"], 13)

    def test_simkl_ids_for_another_season_do_not_block_agreeing_trackers(self):
        client = mongomock.MongoClient()
        db = client["anisync_test"]
        # Kitsu's mapping shares Simkl's one-show ID; Simkl tags that show with Season 3 Part 2's IDs.
        db.fribb_mappings.insert_one({"mal_id": 61987, "anilist_id": 195516, "kitsu_id": 50021, "simkl_id": 2909052})
        rows = [
            self._row("mal", "Apothecary Diaries S3", 11, mal_id="61987"),
            self._row("anilist", "Apothecary Diaries S3", 11, anilist_id="195516", mal_id="61987"),
            self._row("kitsu", "Apothecary Diaries S3", 11, kitsu_id="50021"),
            self._row("simkl", "Apothecary Diaries", 3, simkl_id="2909052", mal_id="62841", anilist_id="200927"),
        ]
        merged = history.HistoryShows()
        with patch.object(history, "db", db):
            history._merge_rows(rows, merged, tracker_totals=True)
        self.assertEqual(merged.conflicts, [])
        show = merged["61987"]
        self.assertEqual((show["anilist_id"], show["kitsu_id"]), ("195516", "50021"))
        self.assertEqual(show["progress"], 11)

    def test_true_tracker_conflict_is_dropped_and_recorded(self):
        client = mongomock.MongoClient()
        db = client["anisync_test"]
        # Two different entries merged: the trackers' own IDs clash on several fields at once.
        rows = [
            self._row("mal", "Beastars Final Season", 12, mal_id="10"),
            self._row("anilist", "Beastars Final Season", 5, anilist_id="100", mal_id="10"),
            self._row("simkl", "Beastars Final Season", 12, simkl_id="300", anilist_id="100", mal_id="11"),
            self._row("anilist", "Beastars Final Season", 3, anilist_id="101", mal_id="11"),
        ]
        merged = history.HistoryShows()
        with patch.object(history, "db", db):
            history._merge_rows(rows, merged, tracker_totals=True)

        self.assertEqual(dict(merged), {})
        self.assertEqual(len(merged.conflicts), 1)
        self.assertEqual(merged.conflicts[0]["title"], "Beastars Final Season")
        self.assertIn("MAL", merged.conflicts[0]["ids_text"])

    def test_tracker_own_id_beats_another_trackers_guess_when_one_field_clashes(self):
        client = mongomock.MongoClient()
        db = client["anisync_test"]
        db.fribb_mappings.insert_one({"mal_id": "20", "anilist_id": "200", "kitsu_id": 457, "simkl_id": "777"})
        # Irregular S3: Simkl lists an older Kitsu ID (45700-style), Kitsu's own entry and the mapping agree on 457.
        rows = [
            self._row("mal", "Irregular S3", 13, mal_id="20"),
            self._row("simkl", "Irregular S3", 13, mal_id="20", anilist_id="200", kitsu_id="111", simkl_id="777"),
            self._row("kitsu", "Irregular S3", 13, kitsu_id="457"),
        ]
        merged = history.HistoryShows()
        with patch.object(history, "db", db):
            history._merge_rows(rows, merged, tracker_totals=True)
        self.assertEqual(merged.conflicts, [])
        self.assertEqual(merged["20"]["kitsu_id"], "457")
        self.assertEqual(merged["20"]["progress"], 13)

    async def test_watched_push_records_conflicts_in_skipped_and_reasons(self):
        hist = history.HistoryShows()
        hist.conflicts.append({"title": "Beastars Final Season", "conflicts": {"mal_id": ["10", "99"]}, "ids_text": "MAL 10/99"})
        hist.conflicts.append({"title": "Kaguya Movie", "conflicts": {"kitsu_id": ["1", "2"]}, "ids_text": "Kitsu 1/2"})
        result = PushResult()
        grant = {"_id": "u1", "link_id": "lnk1", "watched_sync_enabled": True, "watched_consent": "wc1", "watched_request": "req1"}

        with (
            patch.object(watched_push, "exact_user", return_value={"uid": "u1", "is_guest": False}),
            patch.object(watched_push, "read_state", return_value={}),
            patch.object(watched_push, "read_completed_marked", return_value=set()),
            patch.object(watched_push, "fetch_tracker_shows", AsyncMock(return_value=hist)),
            patch.object(watched_push, "warm_metadata", AsyncMock(return_value=False)),
            patch.object(watched_push, "project_watched_titles", return_value=([], 0)),
        ):
            await watched_push._sync("stremio", grant, "full", result, lambda: None)

        self.assertTrue(result.partial)
        self.assertFalse(result.retry)
        self.assertEqual(result.skipped_conflicts, 2)
        self.assertIn("id_conflict:2", result.reasons)
        self.assertEqual(len(result.skipped_items), 2)
        self.assertIn("Trackers disagree on which show this is", result.skipped_items[0]["detail"])
        prog = watched_push._progress_doc("running", "pushing", "req1", 0, 0, result)
        self.assertEqual(prog["skipped"], 2)

        client = mongomock.MongoClient()
        grant_col = client["db"]["stremio_user_grants"]
        grant_col.insert_one({"_id": "u1", "link_id": "lnk1", "watched_sync_enabled": True, "watched_consent": "wc1", "watched_request": "req1"})
        with (
            patch.object(watched_push, "grants", return_value=grant_col),
            patch.object(watched_push, "account_lock", return_value=nullcontext()),
        ):
            watched_push._finish("stremio", grant, "full", result, "partial")

        saved_grant = grant_col.find_one({"_id": "u1"})
        status = watched_push.get_sync_status("stremio", saved_grant)
        self.assertEqual(status["last"]["counts"]["skipped_conflicts"], 2)
        self.assertEqual(len(status["last"]["items"]["skipped"]), 2)


class TestEpisodeTotals(unittest.IsolatedAsyncioTestCase):

    async def test_library_episodes_falls_back_to_kitsu_when_anizip_has_no_count(self):
        job = {"uid": "u1", "content_type": "series", "videos": []}
        parsed = types.SimpleNamespace(season=1)
        ids = types.SimpleNamespace(kitsu_id="100", mal_id="200", anilist_id="300", simkl_id=None)
        with (
            patch.object(playback_events, "get_user_anime_meta_status", return_value=None),
            patch("app.routes.meta.fetch_anizp_metadata", AsyncMock(return_value={})),
            patch("app.api.kitsu.get_episode_count", AsyncMock(return_value=12)) as kitsu_ep_mock,
        ):
            eps = await playback_events._library_episodes(job, ids, parsed)
        self.assertEqual(eps, [(1, 12)])
        kitsu_ep_mock.assert_awaited_once_with("100")

    async def test_whole_show_mark_on_airing_show_stops_at_newest_aired_episode(self):
        job = {"uid": "u1", "content_type": "series", "videos": []}
        parsed = types.SimpleNamespace(season=None)
        ids = types.SimpleNamespace(kitsu_id="50966", mal_id="62484", anilist_id="198727", simkl_id=None)
        with (
            patch.object(playback_events, "get_user_anime_meta_status", return_value={"total_episodes": 11}),
            patch.object(playback_events, "_aired_episode_cap", return_value=10),
        ):
            self.assertEqual(await playback_events._library_episodes(job, ids, parsed), [(1, 10)])
        with (
            patch.object(playback_events, "get_user_anime_meta_status", return_value={"total_episodes": 11}),
            patch.object(playback_events, "_aired_episode_cap", return_value=0),
        ):
            self.assertEqual(await playback_events._library_episodes(job, ids, parsed), [])
        with (
            patch.object(playback_events, "get_user_anime_meta_status", return_value={"total_episodes": 12}),
            patch.object(playback_events, "_aired_episode_cap", return_value=None),
        ):
            self.assertEqual(await playback_events._library_episodes(job, ids, parsed), [(1, 12)])

    def test_airing_show_without_kitsu_count_uses_tracker_count(self):
        from app.services.watched_titles import _series_total

        self.assertEqual(_series_total({"episodeCount": None}, [], 12), 12)
        self.assertEqual(_series_total({"episodeCount": 24}, [], 12), 12)
        self.assertEqual(_series_total({"episodeCount": None}, [], None), 0)


_nuvio_snapshot_patches = []


def setUpModule():
    # Nuvio sync tests run without the saved watched-history copy (it lives in the database).
    from unittest.mock import patch as _patch

    for target, new in (
        ("app.services.nuvio_watched_push._load_snapshot", lambda *_a, **_k: None),
        ("app.services.nuvio_watched_push._save_snapshot", lambda *_a, **_k: None),
    ):
        patcher = _patch(target, new)
        patcher.start()
        _nuvio_snapshot_patches.append(patcher)


def tearDownModule():
    while _nuvio_snapshot_patches:
        _nuvio_snapshot_patches.pop().stop()
