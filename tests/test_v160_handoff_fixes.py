import tests  # noqa: F401  isort: skip

import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import httpx
import mongomock

from app.api import kitsu as kitsu_api
from app.api import nuvio as nuvio_api
from app.api import stremio as stremio_api
from app.factory import create_app
from app.lib.watched_bitfield import add_watched
from app.routes.auth import kitsu as kitsu_routes
from app.routes.catalog.watchlist.combined import handler as combined_handler
from app.routes.catalog.watchlist.combined.merger import merge_tracker_entries
from app.services import kitsu_auth, nuvio_watched_push, stremio_watched_push
from app.services.db import kitsu_grants, playback_grants, watched_push_state
from app.services.watched_titles import PushResult, WatchedTitle, pending_titles


def _mal(mal_id: int, title: str = "Show"):
    return {"node": {"id": mal_id, "title": title}, "list_status": {"status": "watching", "num_episodes_watched": 1}}


def _al(al_id: int, mal_id: int | None = None, title: str = "Show"):
    media = {"id": al_id, "title": {"romaji": title}}
    if mal_id is not None:
        media["idMal"] = mal_id
    return {"media": media, "progress": 1}


def _simkl(simkl_id: int, mal_id: int | None = None, al_id: int | None = None, title: str = "Show"):
    ids = {"simkl": simkl_id}
    if mal_id is not None:
        ids["mal"] = mal_id
    if al_id is not None:
        ids["anilist"] = al_id
    return {"show": {"title": title, "ids": ids}, "status": "watching"}


def _kitsu(kitsu_id: int, title: str = "Show"):
    return {
        "kitsu_id": str(kitsu_id),
        "status": "current",
        "progress": 1,
        "updatedAt": "2026-12-14T12:00:00Z",
        "anime": {"titles": {"en": title}, "posterImage": {}, "episodeCount": 12},
    }


class TestCombinedMergerSimklMismatch(unittest.TestCase):
    def test_mal_and_anilist_agreement_merges_despite_different_simkl_id(self):
        # Apothecary Diaries S3: MAL 61987 + AniList agree, Simkl groups seasons under 2830472 vs mapping 2909052.
        merged = merge_tracker_entries(
            [_mal(61987, "Apothecary S3")],
            [_al(180000, mal_id=61987, title="Apothecary S3")],
            [_simkl(2830472, mal_id=61987, al_id=180000, title="Apothecary")],
            [_kitsu(50021, "Apothecary S3")],
            {"50021": {"mal_id": "61987", "anilist_id": "180000", "simkl_id": "2909052"}},
        )
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["kitsu_id"], "50021")
        self.assertEqual(merged[0]["mal_id"], "61987")
        self.assertIsNotNone(merged[0]["mal_item"])
        self.assertIsNotNone(merged[0]["kitsu_item"])

    def test_simkl_row_for_other_season_does_not_block_primary_merge(self):
        # Simkl 2909052 is tagged MAL 62841 / AniList 200927 (another entry),
        # while Kitsu 50021 maps to MAL 61987 + Simkl 2909052. The MAL/AniList row must still merge.
        merged = merge_tracker_entries(
            [_mal(61987, "Apothecary S3")],
            [_al(195516, mal_id=61987, title="Apothecary S3")],
            [_simkl(2909052, mal_id=62841, al_id=200927, title="Apothecary")],
            [_kitsu(50021, "Apothecary S3")],
            {"50021": {"mal_id": "61987", "anilist_id": "195516", "simkl_id": "2909052"}},
        )
        kitsu_rows = [item for item in merged if item.get("kitsu_item")]
        self.assertEqual(len(kitsu_rows), 1)
        self.assertEqual(kitsu_rows[0]["mal_id"], "61987")
        self.assertIsNotNone(kitsu_rows[0]["mal_item"])
        self.assertIsNotNone(kitsu_rows[0]["anilist_item"])
        # The Simkl row for the other entry stays on its own (dropped later as Simkl-only in Watching).
        self.assertEqual(len(merged), 2)
        self.assertTrue(any(item.get("simkl_id") == "2909052" and not item.get("kitsu_item") for item in merged))

    def test_conflicting_mal_or_anilist_stays_separate(self):
        merged = merge_tracker_entries(
            [_mal(100)],
            [_al(200, mal_id=100)],
            [],
            [_kitsu(50)],
            {"50": {"mal_id": "100", "anilist_id": "999"}},
        )
        self.assertEqual(len(merged), 2)

    def test_simkl_only_mismatch_without_primary_agreement_stays_separate(self):
        merged = merge_tracker_entries(
            [],
            [],
            [_simkl(111)],
            [_kitsu(50)],
            {"50": {"simkl_id": "222"}},
        )
        self.assertEqual(len(merged), 2)


class TestCombinedWatchingSimklOnlyFilter(unittest.IsolatedAsyncioTestCase):
    async def _run_handler(self, user, *, mal_list=(), al_list=(), simkl_list=(), mal_raises=False, al_raises=False):
        captured = {}

        async def fake_render(
            _user, _uid, _ctype, _cid, comb_status, _filters, _offset, _limit, tracker_lists, kitsu_entries, *, drop_simkl_only=False
        ):
            items = merge_tracker_entries(*tracker_lists, kitsu_entries, {})
            if comb_status == "watching" and drop_simkl_only:
                items = [
                    i for i in items
                    if not (i.get("simkl_item") and not i.get("mal_item") and not i.get("anilist_item") and not i.get("kitsu_item"))
                ]
            captured["items"] = items
            captured["drop_simkl_only"] = drop_simkl_only
            return [], False

        async def fake_mal(*_a, **_kw):
            if mal_raises:
                raise RuntimeError("mal down")
            return list(mal_list)

        async def fake_al(*_a, **_kw):
            if al_raises:
                raise RuntimeError("al down")
            return {"lists": [{"entries": list(al_list)}]}

        app = create_app()
        with (
            patch.object(combined_handler, "_render_combined_list", side_effect=fake_render),
            patch.object(combined_handler, "active_kitsu_link", return_value=None),
            patch("app.services.db.get_or_refresh_mal_token", AsyncMock(return_value="mal-tok")),
            patch("app.routes.catalog.watchlist.combined.fetcher.get_cached_mal_user_anime_list", side_effect=fake_mal),
            patch("app.routes.catalog.watchlist.combined.fetcher.get_cached_anilist_user_anime_list", side_effect=fake_al),
            patch("app.routes.catalog.watchlist.combined.fetcher.get_cached_simkl_user_anime_list", AsyncMock(return_value=list(simkl_list))),
        ):
            async with app.test_request_context("/u1/catalog/anime/comb_watching.json"):
                await combined_handler.handle_combined_catalog(user, "u1", "anime", "comb_watching", {})
        return captured

    async def test_drops_simkl_only_watching_when_mal_succeeds(self):
        user = {"uid": "u1", "mal_access_token": "m", "simkl_access_token": "s"}
        res = await self._run_handler(user, mal_list=[_mal(1)], simkl_list=[_simkl(10, mal_id=1), _simkl(20)])
        self.assertTrue(res["drop_simkl_only"])
        self.assertEqual([i["mal_id"] for i in res["items"]], ["1"])

    async def test_keeps_simkl_only_watching_when_only_simkl_connected(self):
        user = {"uid": "u1", "simkl_access_token": "s"}
        res = await self._run_handler(user, simkl_list=[_simkl(20)])
        self.assertFalse(res["drop_simkl_only"])
        self.assertEqual([i["simkl_id"] for i in res["items"]], ["20"])

    async def test_keeps_simkl_only_watching_when_primary_fetches_fail(self):
        user = {"uid": "u1", "mal_access_token": "m", "anilist_token": "a", "anilist_id": "99", "simkl_access_token": "s"}
        res = await self._run_handler(user, simkl_list=[_simkl(20)], mal_raises=True, al_raises=True)
        self.assertFalse(res["drop_simkl_only"])
        self.assertEqual([i["simkl_id"] for i in res["items"]], ["20"])


class TestKitsuAuthFixes(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = mongomock.MongoClient()["anisync_kitsu_fixes"]
        self.app = create_app()
        self.app.secret_key = "test-secret"
        self.user = {
            "uid": "u1",
            "mal_access_token": "mal-tok",
            "kitsu_link_id": "link-1",
            "kitsu_user_id": "777",
            "kitsu_username": "tester",
        }
        self.db.users.insert_one(dict(self.user))
        self.db.kitsu_grants.insert_one({
            "_id": "u1",
            "link_id": "link-1",
            "access_token": "acc",
            "refresh_token": "ref",
            "refresh_token_sha256": "hash-1",
        })

    def _headers(self):
        return {"Origin": "http://localhost"}

    async def test_disconnect_kitsu_never_revokes_shared_token(self):
        with (
            patch.object(kitsu_routes, "_same_origin", return_value=True),
            patch.object(kitsu_routes, "_session_user", return_value=self.user),
            patch.object(kitsu_routes, "unlink_kitsu", return_value=(True, {"refresh_token": "ref", "refresh_token_sha256": "hash-1"})),
            patch.object(kitsu_routes, "invalidate_kitsu_cache"),
            patch.object(kitsu_routes, "has_login", return_value=True),
            patch.object(kitsu_routes, "refresh_proof_after_disconnect"),
            patch.object(kitsu_api, "revoke", AsyncMock()) as revoke_mock,
        ):
            client = self.app.test_client()
            resp = await client.post("/disconnect-kitsu", headers=self._headers())
        self.assertEqual(resp.status_code, 303)
        revoke_mock.assert_not_awaited()

    async def test_connect_kitsu_upstream_errors_return_503_and_bad_creds_400(self):
        cases = [
            (kitsu_api.KitsuOAuthError("transport"), 503, kitsu_routes.KITSU_UNAVAILABLE),
            (TimeoutError("timed out"), 503, kitsu_routes.KITSU_UNAVAILABLE),
            (kitsu_api.KitsuOAuthError("http_error", 502), 503, kitsu_routes.KITSU_UNAVAILABLE),
            (kitsu_api.KitsuOAuthError("invalid_grant", 400), 400, kitsu_routes.SIGN_IN_FAILED),
        ]
        for exc, expected_status, expected_error in cases:
            with self.subTest(exc=type(exc).__name__, status=expected_status):
                with (
                    patch.object(kitsu_routes, "_same_origin", return_value=True),
                    patch.object(kitsu_routes, "_session_user", return_value=self.user),
                    patch.object(kitsu_routes, "_allowed_attempt", return_value=True),
                    patch.object(kitsu_routes, "get_kitsu_grant", return_value=None),
                    patch.object(kitsu_api, "password_login", AsyncMock(side_effect=exc)),
                ):
                    client = self.app.test_client()
                    resp = await client.post(
                        "/connect-kitsu",
                        json={"username": "user@example.com", "password": "secret"},
                        headers=self._headers(),
                    )
                self.assertEqual(resp.status_code, expected_status)
                data = await resp.get_json()
                self.assertEqual(data["error"], expected_error)

    async def test_service_account_guard_blocks_linking_service_id(self):
        token_data = {"access_token": "tok", "refresh_token": "ref", "expires_in": 3600}
        with (
            patch.object(kitsu_routes, "_same_origin", return_value=True),
            patch.object(kitsu_routes, "_session_user", return_value=self.user),
            patch.object(kitsu_routes, "_allowed_attempt", return_value=True),
            patch.object(kitsu_routes, "get_kitsu_grant", return_value=None),
            patch.object(kitsu_api, "password_login", AsyncMock(return_value=token_data)),
            patch.object(kitsu_api, "get_self", AsyncMock(return_value={"id": "999000111", "username": "svc"})),
            patch.object(kitsu_routes, "get_service_kitsu_user_id", AsyncMock(return_value="999000111")),
            patch.object(kitsu_routes, "link_kitsu") as link_mock,
        ):
            client = self.app.test_client()
            resp = await client.post(
                "/connect-kitsu",
                json={"username": "svc@example.com", "password": "secret"},
                headers=self._headers(),
            )
        self.assertEqual(resp.status_code, 403)
        data = await resp.get_json()
        self.assertEqual(data["error"], kitsu_routes.KITSU_SERVICE_ACCOUNT)
        link_mock.assert_not_called()

    async def test_service_account_guard_skips_when_service_id_unknown(self):
        with (
            patch.object(kitsu_auth, "_get_auth_col", return_value=self.db.kitsu_auth),
            patch.object(kitsu_auth, "kitsu_login_enabled", return_value=False),
        ):
            kitsu_auth._mem_service_user_id = None
            kitsu_auth._mem_service_username = None
            self.assertIsNone(await kitsu_auth.get_service_kitsu_user_id())

    async def test_expired_kitsu_card_renders_explanation_and_reconnect(self):
        async with self.app.test_request_context("/configure"):
            html = await self.app.jinja_env.get_template("configure/_accounts.html").render_async(
                user={"uid": "u1", "kitsu_username": "tester"},
                kitsu_connected=True,
                kitsu_expired=True,
                simkl_reconnect_needed=False,
                simkl_reconnect_reason=None,
                playback_owner=True,
                compare_trackers_available=False,
                url_for=lambda endpoint, **_kw: f"/{endpoint}",
            )
        self.assertIn("Kitsu signed AniSync out.", html)
        self.assertIn("Reconnect", html)
        self.assertIn("#kitsuLoginModal", html)


class TestStremioCompletedMark(unittest.IsolatedAsyncioTestCase):
    def _existing_item(self, content_id: str, total: int, *, all_watched: bool = False, times_watched: int = 0):
        videos = [f"{content_id}:{ep}" for ep in range(1, total + 1)]
        watched_field = add_watched(None, videos, 0, total) if all_watched else None
        old_mtime = (datetime.now(UTC) - timedelta(hours=1)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        return {
            "_id": content_id,
            "name": "Show",
            "type": "series",
            "removed": True,
            "temp": True,
            "_mtime": old_mtime,
            "state": {
                "lastWatched": old_mtime,
                "timesWatched": times_watched,
                "flaggedWatched": 0,
                "video_id": None,
                "watched": watched_field,
            },
        }

    async def test_completed_series_sets_times_watched_and_keeps_hidden(self):
        title = WatchedTitle("42", "series", 12, 12, "Completed Show", completed=True)
        put_calls = []
        marked_calls = []
        with (
            patch.object(stremio_api, "datastore_meta_library", AsyncMock(return_value=({}, set()))),
            patch.object(stremio_api, "datastore_get_library", AsyncMock(return_value=[])),
            patch.object(stremio_api, "datastore_put_library", AsyncMock(side_effect=lambda _k, rows: put_calls.extend(rows))),
        ):
            result = PushResult()
            await stremio_watched_push.push(
                {"auth_key": "k"},
                [(title, 0)],
                before_write=lambda: None,
                checkpoint=lambda _c: None,
                result=result,
                completed_marked=set(),
                mark_completed=lambda ids: marked_calls.append(set(ids)),
            )
        self.assertEqual(len(put_calls), 1)
        self.assertTrue(put_calls[0]["removed"])
        self.assertTrue(put_calls[0]["temp"])
        self.assertEqual(put_calls[0]["state"]["timesWatched"], 1)
        self.assertEqual(put_calls[0]["state"]["flaggedWatched"], 0)
        self.assertEqual(marked_calls, [{"42"}])

    async def test_watching_series_does_not_set_times_watched(self):
        title = WatchedTitle("43", "series", 5, 12, "Watching Show", completed=False)
        put_calls = []
        with (
            patch.object(stremio_api, "datastore_meta_library", AsyncMock(return_value=({}, set()))),
            patch.object(stremio_api, "datastore_get_library", AsyncMock(return_value=[])),
            patch.object(stremio_api, "datastore_put_library", AsyncMock(side_effect=lambda _k, rows: put_calls.extend(rows))),
        ):
            await stremio_watched_push.push(
                {"auth_key": "k"},
                [(title, 0)],
                before_write=lambda: None,
                checkpoint=lambda _c: None,
                result=PushResult(),
                completed_marked=set(),
                mark_completed=lambda _ids: None,
            )
        self.assertEqual(put_calls[0]["state"]["timesWatched"], 0)

    async def test_full_bitfield_with_zero_times_watched_still_updates(self):
        title = WatchedTitle("44", "series", 12, 12, "Already Bitfield", completed=True)
        existing = self._existing_item("kitsu:44", 12, all_watched=True, times_watched=0)
        put_calls = []
        with (
            patch.object(stremio_api, "datastore_meta_library", AsyncMock(return_value=({"kitsu:44": 1}, set()))),
            patch.object(stremio_api, "datastore_get_library", AsyncMock(return_value=[existing])),
            patch.object(stremio_api, "datastore_put_library", AsyncMock(side_effect=lambda _k, rows: put_calls.extend(rows))),
        ):
            result = PushResult()
            await stremio_watched_push.push(
                {"auth_key": "k"},
                [(title, 12)],
                before_write=lambda: None,
                checkpoint=lambda _c: None,
                result=result,
                completed_marked=set(),
                mark_completed=lambda _ids: None,
            )
        self.assertEqual(len(put_calls), 1)
        self.assertEqual(put_calls[0]["state"]["timesWatched"], 1)
        self.assertEqual(result.updated_items[0]["detail"], "Marked completed")

    async def test_already_marked_title_is_not_remarked_after_user_unmarks(self):
        title = WatchedTitle("45", "series", 12, 12, "Unmarked By User", completed=True)
        # pending_titles skips it once completed_marked contains the id.
        self.assertEqual(pending_titles([title], {"45": 12}, {"45"}), [])
        # Even if passed directly with episodes already matching, timesWatched stays 0 when already marked.
        existing = self._existing_item("kitsu:45", 12, all_watched=True, times_watched=0)
        self.assertIsNone(stremio_watched_push._change(existing, title, 12, mark_completed=False))

    async def test_movie_behaviour_unchanged(self):
        movie = WatchedTitle("46", "movie", 1, 1, "Film", completed=False)
        item = stremio_watched_push._new_item(movie, datetime.now(UTC))
        changed = stremio_watched_push._change(item, movie, 0, mark_completed=False)
        self.assertEqual(changed["timesWatched"], 1)


class TestNuvioCompletedMark(unittest.IsolatedAsyncioTestCase):
    def _grant(self):
        return {"_id": "u1", "account_id": "acc-1", "profile_id": "p1", "profile_index": 1}

    async def _run_nuvio(self, pending, existing_rows, *, completed_marked=None, write_limit=10_000):
        profile = nuvio_api.Profile(id="p1", index=1, name="Main", uses_primary_addons=False, locked=False)
        pushed = []
        marked = []
        async def fake_with_access(_g, fn):
            return await fn("tok")

        with (
            patch.object(nuvio_watched_push, "WRITE_LIMIT", write_limit),
            patch.object(nuvio_watched_push.nuvio_user_auth, "with_access", side_effect=fake_with_access),
            patch.object(nuvio_api, "profiles", AsyncMock(return_value=[profile])),
            patch.object(nuvio_api, "watched_cursor", AsyncMock(return_value=1)),
            patch.object(nuvio_api, "watched_page", AsyncMock(return_value=list(existing_rows))),
            patch.object(nuvio_api, "push_watched", AsyncMock(side_effect=lambda _t, _p, rows: pushed.extend(rows))),
        ):
            result = PushResult()
            await nuvio_watched_push.push(
                self._grant(),
                pending,
                before_write=lambda: None,
                checkpoint=lambda _c: None,
                result=result,
                completed_marked=completed_marked or set(),
                mark_completed=lambda ids: marked.extend(ids),
            )
        return pushed, marked, result

    async def test_completed_series_gets_whole_show_row(self):
        title = WatchedTitle("101", "series", 2, 2, "Done Show", completed=True)
        pushed, marked, result = await self._run_nuvio([(title, 0)], [])
        self.assertEqual(len(pushed), 3)
        self.assertEqual([(r["season"], r["episode"]) for r in pushed], [(1, 1), (1, 2), (None, None)])
        self.assertEqual(marked, ["101"])
        self.assertEqual(result.updated_items[0]["detail"], "Marked completed")

    async def test_no_duplicate_when_whole_show_row_exists(self):
        title = WatchedTitle("102", "series", 2, 2, "Already Whole", completed=True)
        existing = [
            {"id": "1", "user_id": "acc-1", "profile_id": 1, "content_id": "kitsu:102", "content_type": "series", "season": 1, "episode": 1},
            {"id": "2", "user_id": "acc-1", "profile_id": 1, "content_id": "kitsu:102", "content_type": "series", "season": 1, "episode": 2},
            {"id": "3", "user_id": "acc-1", "profile_id": 1, "content_id": "kitsu:102", "content_type": "series", "season": None, "episode": None},
        ]
        pushed, marked, _result = await self._run_nuvio([(title, 0)], existing)
        self.assertEqual(pushed, [])
        self.assertEqual(marked, ["102"])

    async def test_watching_series_gets_no_whole_show_row(self):
        title = WatchedTitle("103", "series", 2, 12, "Partly Watched", completed=False)
        pushed, marked, _result = await self._run_nuvio([(title, 0)], [])
        self.assertEqual([(r["season"], r["episode"]) for r in pushed], [(1, 1), (1, 2)])
        self.assertEqual(marked, [])

    async def test_already_marked_not_repeated_and_write_limit_respected(self):
        title = WatchedTitle("104", "series", 2, 2, "Marked Once", completed=True)
        pushed, marked, _result = await self._run_nuvio([(title, 2)], [], completed_marked={"104"})
        self.assertEqual(pushed, [])
        self.assertEqual(marked, [])

        # WRITE_LIMIT = 2 allows the 2 episode rows, stops before the 3rd (whole-show) row and marks partial/retry.
        pushed2, marked2, result2 = await self._run_nuvio([(title, 0)], [], write_limit=2)
        self.assertEqual(len(pushed2), 2)
        self.assertEqual(marked2, [])
        self.assertTrue(result2.partial)
        self.assertTrue(result2.retry)


if __name__ == "__main__":
    unittest.main()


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
