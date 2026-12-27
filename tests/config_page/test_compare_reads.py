import tests  # noqa: F401  isort: skip

import unittest
from unittest.mock import AsyncMock, patch

import mongomock


class TestCompareReads(unittest.IsolatedAsyncioTestCase):
    async def test_relink_during_slower_read_drops_old_account_rows(self):
        from app.services import tracker_compare as tc

        user = {"uid": "u1", "mal_id": "1", "mal_access_token": "m", "anilist_id": "2", "anilist_token": "a"}
        current = {"mal": "mal:1"}

        def _entry(tracker, mal_id):
            return tc.TrackerEntry(
                tracker=tracker, title="T", mal_id=mal_id, anilist_id=None, kitsu_id=None, simkl_id=None,
                raw_status="watching", canonical_status="watching", is_rewatching=False, progress=1,
                score_10=None, score_display="Unrated",
            )

        async def _read(u, tracker, key, grant):
            if tracker == "anilist":
                current["mal"] = "mal:999"  # MAL relinked while AniList was still loading
            return tc.TrackerReadResult(tracker, [_entry(tracker, "5")], complete=True)

        def _matches(uid, tracker, key):
            return tracker != "mal" or current["mal"] == key

        with (
            patch.object(tc, "get_kitsu_grant", return_value=None),
            patch.object(tc, "_read_tracker_with_cache", side_effect=_read),
            patch.object(tc, "_account_still_matches", side_effect=_matches),
            patch.object(tc, "_resolve_cross_ids", return_value=({"anilist": {}, "kitsu": {}, "simkl": {}}, {})),
        ):
            out = await tc.build_tracker_comparison(user, only_diff=False)
        self.assertIn("mal", out["incomplete_trackers"])
        for row in out["rows"]:
            self.assertNotIn("mal", row["entries"])

    async def test_malformed_mal_row_marks_incomplete(self):
        from app.services import tracker_compare as tc

        with patch.object(tc.mal_api, "get_user_anime_list", AsyncMock(return_value={"data": [{}], "paging": {}})):
            res = await tc._fetch_mal_complete("tok")
        self.assertFalse(res.complete)

    async def test_kitsu_malformed_next_link_is_incomplete(self):
        from app.api import kitsu as kitsu_api

        last = {"data": []}
        for bad_next in ({}, "", {"href": ""}, {"href": " "}, {"href": None}, {"href": "#next"}, "#next", "LINKS_LIST"):
            first = {"data": [], "links": [] if bad_next == "LINKS_LIST" else {"next": bad_next}}
            edge = AsyncMock(side_effect=[first, last])
            with patch.object(kitsu_api, "_edge", edge):
                res = await kitsu_api.get_library("tok", "9")
            self.assertFalse(res.complete, bad_next)
            self.assertEqual(edge.await_count, 1, bad_next)
            fav_edge = AsyncMock(side_effect=[first, last])
            with patch.object(kitsu_api, "_edge", fav_edge):
                res = await kitsu_api.get_favorites("tok", "9")
            self.assertFalse(res.complete, bad_next)
            self.assertEqual(fav_edge.await_count, 1, bad_next)
        with patch.object(kitsu_api, "_edge", AsyncMock(return_value=last)):
            res = await kitsu_api.get_library("tok", "9")
        self.assertTrue(res.complete)

    async def test_null_anilist_group_keeps_valid_groups(self):
        from app.services import tracker_compare as tc

        def _group(al_id):
            return {"isCustomList": False, "entries": [{"status": "CURRENT", "progress": 1, "score": 0, "media": {"id": al_id, "title": {"romaji": f"A{al_id}"}}}]}

        data = {"data": {"MediaListCollection": {"lists": [_group(1), None, _group(2)], "hasNextChunk": False}, "User": {"mediaListOptions": {"scoreFormat": "POINT_10"}}}}
        with patch.object(tc.anilist_api, "_gql", AsyncMock(return_value=data)):
            res = await tc._fetch_anilist_complete({"anilist_id": "1"}, "tok")
        self.assertFalse(res.complete)
        self.assertEqual([e.anilist_id for e in res.entries], ["1", "2"])

    async def test_malformed_simkl_row_marks_incomplete(self):
        from app.services import tracker_compare as tc

        with patch.object(tc, "get_simkl_library", AsyncMock(return_value=[{}])):
            res = await tc._fetch_simkl_complete("u1", "tok")
        self.assertFalse(res.complete)

    async def test_bad_progress_row_keeps_valid_rows(self):
        from types import SimpleNamespace

        from app.services import tracker_compare as tc

        def _simkl(i, progress):
            return {"status": "watching", "watched_episodes_count": progress, "show": {"title": f"S{i}", "ids": {"simkl": i}}}

        items = [_simkl(1, 2), _simkl(2, "bad"), _simkl(3, 4), _simkl(4, float("inf"))]
        with patch.object(tc, "get_simkl_library", AsyncMock(return_value=items)):
            res = await tc._fetch_simkl_complete("u1", "tok")
        self.assertFalse(res.complete)
        self.assertEqual([e.simkl_id for e in res.entries], ["1", "3"])

        def _kitsu(i, progress):
            return {"kitsu_id": str(i), "status": "current", "progress": progress, "anime": {"canonicalTitle": f"K{i}"}}

        library = SimpleNamespace(entries=[_kitsu(1, 2), _kitsu(2, "bad"), _kitsu(3, 4)], complete=True)
        with patch.object(tc, "call_with_kitsu_token", AsyncMock(return_value=library)):
            res = await tc._fetch_kitsu_complete({"kitsu_user_id": "9"}, "u1", "link")
        self.assertFalse(res.complete)
        self.assertEqual([e.kitsu_id for e in res.entries], ["1", "3"])

    async def test_kitsu_row_without_anime_marks_incomplete(self):
        from types import SimpleNamespace

        from app.services import tracker_compare as tc

        library = SimpleNamespace(entries=[{"status": "current", "progress": 3}], complete=True)
        with patch.object(tc, "call_with_kitsu_token", AsyncMock(return_value=library)):
            res = await tc._fetch_kitsu_complete({"kitsu_user_id": "9"}, "u1", "link")
        self.assertFalse(res.complete)

    async def test_null_anilist_list_marks_incomplete(self):
        from app.services import tracker_compare as tc

        data = {"data": {"MediaListCollection": {"lists": [None], "hasNextChunk": False}, "User": {"mediaListOptions": {"scoreFormat": "POINT_10"}}}}
        with patch.object(tc.anilist_api, "_gql", AsyncMock(return_value=data)):
            res = await tc._fetch_anilist_complete({"anilist_id": "1"}, "tok")
        self.assertFalse(res.complete)

    def test_anilist_alias_from_fetched_entry_merges_rows(self):
        from app.services import tracker_compare as tc

        def _entry(tracker, **ids):
            return tc.TrackerEntry(
                tracker=tracker, title="T", mal_id=ids.get("mal"), anilist_id=ids.get("al"),
                kitsu_id=ids.get("kitsu"), simkl_id=None, raw_status="watching", canonical_status="watching",
                is_rewatching=False, progress=1, score_10=None, score_display="Unrated",
            )

        al = _entry("anilist", al="7", mal="50")
        kitsu = _entry("kitsu", kitsu="900")
        maps = {"anilist": {}, "kitsu": {"900": {"anilist_id": "7"}}, "simkl": {}}
        with patch.object(tc, "id_cache_collection", mongomock.MongoClient().db.ids), patch.object(
            tc.db, "fribb_mappings", mongomock.MongoClient().db.fribb, create=True
        ):
            built, _ = tc._resolve_cross_ids([al, kitsu])
        built["kitsu"].update(maps["kitsu"])
        self.assertEqual(tc._canonical_row_key(al, built), "mal:50")
        self.assertEqual(tc._canonical_row_key(kitsu, built), "mal:50")

    async def test_simkl_read_comes_from_the_shared_library(self):
        from app.services import tracker_compare as tc

        library = AsyncMock(return_value=[])
        with patch.object(tc, "get_simkl_library", library):
            res = await tc._fetch_simkl_complete("u1", "tok")
        library.assert_awaited_once_with("u1", "tok", max_age=tc.CATALOG_FRESH_FOR, respect_budget=True)
        self.assertTrue(res.complete)
