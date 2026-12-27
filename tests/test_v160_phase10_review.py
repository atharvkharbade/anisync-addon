"""Regression tests for ID caching, dub paging, previews, day filters and the tracker compare page."""

import tests  # noqa: F401  isort: skip

import datetime
import unittest
import urllib.parse
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import mongomock

from app.factory import create_app
from app.services.spoiler_protection import sign_blur_url


class _Stream:
    def __init__(self, status_code=200, headers=None, chunks=None):
        self.status_code = status_code
        self.headers = headers or {}
        self._chunks = chunks or []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def aiter_raw(self):
        for chunk in self._chunks:
            yield chunk


class AniZipLate404Test(unittest.IsolatedAsyncioTestCase):
    async def test_late_404_does_not_replace_positive_alias_record(self):
        from app.routes.meta import fetchers

        db = mongomock.MongoClient().db
        col = db.anizp_meta_cache
        positive = {"episodes": {"1": {"airdate": "2020-01-01"}}, "mappings": {"mal_id": 50, "anilist_id": 7}}

        class _Client:
            async def get(self, url, params=None, timeout=None):
                # While this request waited, another request wrote the alias key.
                col.update_one(
                    {"key": "mal_50"},
                    {"$set": {"key": "mal_50", "data": positive, "expires_at": datetime.datetime(2099, 1, 1)}},
                    upsert=True,
                )
                return httpx.Response(404, request=httpx.Request("GET", url))

        with patch("app.services.db.db", db), patch.object(fetchers, "get_client", return_value=_Client()):
            result = await fetchers.fetch_anizp_metadata(mal_id="50")

        self.assertEqual(result, positive)
        doc = col.find_one({"key": "mal_50"})
        self.assertEqual(doc["data"], positive)
        self.assertNotIn("is_miss", doc)

    async def test_positive_write_between_reread_and_miss_write_wins(self):
        from app.routes.meta import fetchers

        db = mongomock.MongoClient().db
        col = db.anizp_meta_cache
        col.create_index("key", unique=True)
        positive = {"episodes": {"1": {"airdate": "2020-01-01"}}, "mappings": {"mal_id": 52}}
        real_find_one = col.find_one
        state = {"reads": 0}

        def _find_one(query, *a, **k):
            result = real_find_one(query, *a, **k)
            state["reads"] += 1
            if state["reads"] == 2:
                # The re-read just saw no document; a positive write lands right after it.
                col.insert_one({"key": "mal_52", "data": positive, "expires_at": datetime.datetime(2099, 1, 1)})
            return result

        class _Client:
            async def get(self, url, params=None, timeout=None):
                return httpx.Response(404, request=httpx.Request("GET", url))

        with (
            patch("app.services.db.db", db),
            patch.object(col, "find_one", side_effect=_find_one),
            patch.object(db, "get_collection", return_value=col),
            patch.object(fetchers, "get_client", return_value=_Client()),
        ):
            result = await fetchers.fetch_anizp_metadata(mal_id="52")

        self.assertEqual(result, positive)
        doc = real_find_one({"key": "mal_52"})
        self.assertEqual(doc["data"], positive)
        self.assertNotIn("is_miss", doc)

    async def test_expired_nonpositive_record_without_miss_flag_gets_a_miss(self):
        from app.routes.meta import fetchers

        db = mongomock.MongoClient().db
        old = datetime.datetime(2020, 1, 1)
        db.anizp_meta_cache.insert_one({"key": "mal_53", "data": {}, "expires_at": old, "updated_at": old})
        hits = []

        class _Client:
            async def get(self, url, params=None, timeout=None):
                hits.append(url)
                return httpx.Response(404, request=httpx.Request("GET", url))

        with patch("app.services.db.db", db), patch.object(fetchers, "get_client", return_value=_Client()):
            await fetchers.fetch_anizp_metadata(mal_id="53")
            await fetchers.fetch_anizp_metadata(mal_id="53")
        self.assertEqual(len(hits), 1)
        self.assertTrue(db.anizp_meta_cache.find_one({"key": "mal_53"})["is_miss"])

    async def test_plain_404_still_writes_a_miss(self):
        from app.routes.meta import fetchers

        db = mongomock.MongoClient().db

        class _Client:
            async def get(self, url, params=None, timeout=None):
                return httpx.Response(404, request=httpx.Request("GET", url))

        with patch("app.services.db.db", db), patch.object(fetchers, "get_client", return_value=_Client()):
            self.assertEqual(await fetchers.fetch_anizp_metadata(mal_id="51"), {})
        self.assertTrue(db.anizp_meta_cache.find_one({"key": "mal_51"})["is_miss"])


class HiddenCatalogDubFilterTest(unittest.IsolatedAsyncioTestCase):
    async def test_dub_filter_runs_before_paging(self):
        from app.services import show_page_catalogs as spc

        app = create_app()
        raw = [{"id": i, "isAdult": False} for i in range(120)]
        metas = [{"id": f"kitsu:{i}", "kitsu_id": str(i), "dubbed": i % 2 == 0} for i in range(120)]

        async def _dub(items, user, catalog_id):
            return [m for m in items if m["dubbed"]]

        async def _passthrough(items, *a, **k):
            return items

        with (
            patch.object(spc, "_read_raw_cache", return_value=raw),
            patch.object(spc, "_anilist_media_to_metas", AsyncMock(return_value=metas)),
            patch.object(spc, "apply_catalog_dub_filter", side_effect=_dub) as dub_mock,
            patch.object(spc, "apply_content_filters", side_effect=_passthrough),
            patch.object(spc, "format_catalog_metas_async", side_effect=_passthrough),
        ):
            async with app.test_request_context("/x"):
                resp = await spc.handle_show_page_catalog(
                    {"uid": "u1", "hide_nsfw": False}, "u1", "anime", "anisync_genre", {"genre": "Action", "skip": "50"}
                )
                body = await resp.get_json()

        dub_mock.assert_called_once()
        ids = [m["id"] for m in body["metas"]]
        # 60 dubbed titles: page two holds the last 10, all dubbed, none repeated from page one.
        self.assertEqual(len(ids), 10)
        self.assertTrue(all(int(i.split(":")[1]) % 2 == 0 for i in ids))
        self.assertEqual(ids[0], "kitsu:100")


class BlurEncodingTest(unittest.IsolatedAsyncioTestCase):
    async def test_encoded_upstream_is_rejected_and_identity_requested(self):
        app = create_app()
        url = "https://media.kitsu.app/ep_1.jpg"
        calls = []

        def _stream(method, target, **kwargs):
            calls.append(kwargs)
            return _Stream(200, headers={"content-encoding": "gzip"}, chunks=[b"x" * 100])

        client = MagicMock()
        client.stream.side_effect = _stream
        with patch("app.routes.poster.get_client", return_value=client):
            resp = await app.test_client().get(
                f"/blur/thumb.jpg?url={urllib.parse.quote(url, safe='')}&sig={sign_blur_url(url)}"
            )
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(calls[0]["headers"]["Accept-Encoding"], "identity")


class RegionAndDateRangeTest(unittest.IsolatedAsyncioTestCase):
    def test_region_normalizer_accepts_non_strings(self):
        from app.services.tmdb import normalize_content_region

        self.assertEqual(normalize_content_region({"x": 1}), "US")
        self.assertEqual(normalize_content_region(["JP"]), "US")
        self.assertEqual(normalize_content_region(" jp "), "JP")

    async def test_preview_with_object_region_is_not_a_500(self):
        from app.routes.catalog.custom import preview_custom_catalog

        payload = {"kind": "tmdb_streaming", "params": {"provider_id": 8, "media": "series"}, "content_region": {"bad": 1}}
        with patch("app.routes.catalog.custom.has_tmdb_credentials", return_value=False):
            body, status = await preview_custom_catalog({"uid": "u1"}, payload)
        self.assertIn(status, (200, 400))

    def test_blank_days_with_a_selected_range_is_rejected(self):
        from app.routes.catalog.custom import canonicalize_custom_params

        for field in ("startedLastDays", "startingNextDays"):
            with self.assertRaisesRegex(ValueError, "Enter a number of days from 1 to 365."):
                canonicalize_custom_params("anilist_search", {"sort": "POPULARITY_DESC", field: ""})
        self.assertNotIn("startedLastDays", canonicalize_custom_params("anilist_search", {"sort": "POPULARITY_DESC"}))

    async def test_request_crossing_midnight_is_not_cached(self):
        from app.routes.catalog import custom

        app = create_app()
        times = iter([
            datetime.datetime(2026, 12, 1, 23, 59, 58, tzinfo=datetime.UTC),
            datetime.datetime(2026, 12, 2, 0, 0, 2, tzinfo=datetime.UTC),
        ])

        class _DT(datetime.datetime):
            @classmethod
            def now(cls, tz=None):
                return next(times, datetime.datetime(2026, 12, 2, 0, 0, 3, tzinfo=datetime.UTC))

        user = {
            "uid": "u1",
            "custom_catalogs": [
                {"id": "anisync_custom_a", "kind": "anilist_search", "name": "R", "params": {"sort": "POPULARITY_DESC", "startedLastDays": 7}}
            ],
        }
        metas = [{"id": "kitsu:1", "kitsu_id": "1", "name": "A"}]

        async def _passthrough(items, *a, **k):
            return items

        with (
            patch.object(custom.datetime, "datetime", _DT),
            patch.object(custom, "fetch_custom_catalog_items", AsyncMock(return_value=(metas, 1, 1))),
            patch.object(custom, "apply_catalog_dub_filter", side_effect=_passthrough),
            patch.object(custom, "apply_content_filters", side_effect=_passthrough),
            patch.object(custom, "format_catalog_metas_async", side_effect=_passthrough, create=True),
        ):
            async with app.test_request_context("/x"):
                resp = await custom.handle_custom_catalog(user, "u1", "anime", "anisync_custom_a", {})
        self.assertIn("no-store", resp.headers["Cache-Control"])


class CompareReviewFixesTest(unittest.IsolatedAsyncioTestCase):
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


if __name__ == "__main__":
    unittest.main()
