import tests  # noqa: F401  isort: skip

import types
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from app.api import nuvio
from app.api import nuvio as nuvio_api
from app.services import nuvio_user_auth, nuvio_watched_push
from app.services.nuvio_watched_push import _read_watched
from app.services.nuvio_watched_push import push as nuvio_push
from app.services.watched_titles import PushResult, WatchedTitle

GRANT = {"account_id": "account", "profile_id": "profile", "profile_index": 2}
PROFILE = nuvio.Profile("profile", 2, "Profile", True, False)
TITLE = WatchedTitle("7", "series", 5, 12, "Series")


class TestNuvioWatched(unittest.IsolatedAsyncioTestCase):
    async def test_chunk_retries_after_access_refresh(self):
        with (
            patch.object(nuvio_user_auth, "access_token", AsyncMock(side_effect=["read"] * 4 + ["stale", "fresh"])) as access,
            patch.object(nuvio, "profiles", AsyncMock(return_value=[PROFILE])),
            patch.object(nuvio, "watched_cursor", AsyncMock(return_value=1)),
            patch.object(nuvio, "watched_page", AsyncMock(return_value=[])),
            patch.object(nuvio, "push_watched", AsyncMock(side_effect=[nuvio.InvalidSession(), None])) as upload,
        ):
            guard = Mock()
            await nuvio_watched_push.push(
                GRANT, [(TITLE, 4)], before_write=guard, checkpoint=Mock(), result=PushResult(),
            )
        self.assertEqual([call.args[0] for call in upload.await_args_list], ["stale", "fresh"])
        self.assertEqual(guard.call_count, 2)
        self.assertEqual(access.await_args.kwargs, {"rejected_token": "stale"})

    async def test_missing_marks_only_and_chunked_under_refresh_wrapper(self):
        uploaded = []

        async def upload(token, profile, rows):
            self.assertEqual((token, profile), ("access", 2))
            uploaded.append([row.copy() for row in rows])

        existing = {"content_id": "kitsu:7", "content_type": "series", "season": 1, "episode": 2}
        checkpoint = Mock()
        result = PushResult()
        with (
            patch.object(nuvio_user_auth, "access_token", AsyncMock(return_value="access")) as access,
            patch.object(nuvio, "profiles", AsyncMock(return_value=[PROFILE])),
            patch.object(nuvio, "watched_cursor", AsyncMock(return_value=1)),
            patch.object(nuvio, "watched_page", AsyncMock(return_value=[existing])),
            patch.object(nuvio, "push_watched", AsyncMock(side_effect=upload)),
            patch.object(nuvio_watched_push, "CHUNK_SIZE", 2),
        ):
            await nuvio_watched_push.push(
                GRANT, [(TITLE, 1)], before_write=Mock(), checkpoint=checkpoint, result=result,
            )
        self.assertEqual([[row["episode"] for row in batch] for batch in uploaded], [[3, 4], [5]])
        self.assertEqual(result.written, 3)
        self.assertEqual(checkpoint.call_count, 2)
        self.assertEqual(access.await_count, 6)  # profiles, cursor, page, cursor, two uploads

    async def test_whole_show_mark_is_not_unexpected(self):
        # Nuvio saves a season/episode-less row when a show is marked complete; the episode rows
        # still decide what's missing, and anything else odd keeps the safety skip.
        rows = [
            {"content_id": "kitsu:7", "content_type": "series", "season": None, "episode": None},
            *({"content_id": "kitsu:7", "content_type": "series", "season": 1, "episode": n} for n in (1, 2, 3, 4)),
            {"content_id": "kitsu:9", "content_type": "series", "season": None, "episode": 3},
        ]
        odd = WatchedTitle("9", "series", 2, 12, "Odd")
        result, uploaded = PushResult(), []

        async def upload(token, profile, sent):
            uploaded.extend(row["episode"] for row in sent)

        with (
            patch.object(nuvio_user_auth, "access_token", AsyncMock(return_value="access")),
            patch.object(nuvio, "profiles", AsyncMock(return_value=[PROFILE])),
            patch.object(nuvio, "watched_cursor", AsyncMock(return_value=1)),
            patch.object(nuvio, "watched_page", AsyncMock(return_value=rows)),
            patch.object(nuvio, "push_watched", AsyncMock(side_effect=upload)),
        ):
            await nuvio_watched_push.push(
                GRANT, [(TITLE, 0), (odd, 0)], before_write=Mock(), checkpoint=Mock(), result=result,
            )
        self.assertEqual(uploaded, [5])
        self.assertEqual(result.written, 1)
        self.assertEqual(len(result.skipped_items), 1)
        self.assertIn("Odd", str(result.skipped_items))
        self.assertNotIn("Series", str(result.skipped_items))

    async def test_cursor_drift_aborts_without_writes_or_checkpoints(self):
        with (
            patch.object(nuvio_user_auth, "access_token", AsyncMock(return_value="access")),
            patch.object(nuvio, "profiles", AsyncMock(return_value=[PROFILE])),
            patch.object(nuvio, "watched_cursor", AsyncMock(side_effect=[1, 2, 2, 3])),
            patch.object(nuvio, "watched_delta", AsyncMock(side_effect=lambda _t, _p, since: [
                {"event_id": since + 1, "operation": "delete", "content_id": "tt1", "season": 1, "episode": 1},
            ])),
            patch.object(nuvio, "watched_page", AsyncMock(return_value=[])),
            patch.object(nuvio, "push_watched", AsyncMock()) as upload,
        ):
            result, checkpoint = PushResult(), Mock()
            await nuvio_watched_push.push(GRANT, [(TITLE, 0)], before_write=Mock(), checkpoint=checkpoint, result=result)
        self.assertTrue(result.partial and result.retry)
        upload.assert_not_awaited()
        checkpoint.assert_not_called()

    async def test_timeout_reconciles_via_next_snapshot(self):
        movie = WatchedTitle("8", "movie", 1, 1, "Film")
        checkpoint = Mock()
        with (
            patch.object(nuvio_user_auth, "access_token", AsyncMock(return_value="access")),
            patch.object(nuvio, "profiles", AsyncMock(return_value=[PROFILE])),
            patch.object(nuvio, "watched_cursor", AsyncMock(return_value=1)),
            patch.object(nuvio, "watched_page", AsyncMock(side_effect=[
                [], [{"content_id": "kitsu:8", "content_type": "movie", "season": None, "episode": None}],
            ])),
            patch.object(nuvio, "push_watched", AsyncMock(side_effect=nuvio.RequestTimeout)) as upload,
        ):
            result = PushResult()
            await nuvio_watched_push.push(GRANT, [(movie, 0)], before_write=Mock(), checkpoint=checkpoint, result=result)
            self.assertTrue(result.partial and result.retry)
            checkpoint.assert_not_called()
            await nuvio_watched_push.push(
                GRANT, [(movie, 0)], before_write=Mock(), checkpoint=checkpoint, result=PushResult(),
            )
        upload.assert_awaited_once()
        self.assertNotIn("episode", upload.await_args.args[2][0])
        checkpoint.assert_called_once()
        self.assertEqual(checkpoint.call_args.args[0], {"8": "movie"})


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


class TestNuvioBadRows(unittest.IsolatedAsyncioTestCase):
    async def test_negative_season_skips_show_x_and_syncs_show_y(self):
        grant = {"account_id": "acc-1", "profile_id": "prof-1", "profile_index": 1}
        profile = nuvio_api.Profile("prof-1", 1, "Main", True, False)
        show_x = WatchedTitle("10", "series", 2, 12, "Show X")
        show_y = WatchedTitle("20", "series", 2, 12, "Show Y")
        rows = [
            {"id": "r1", "user_id": "acc-1", "profile_id": 1, "content_id": "kitsu:10", "content_type": "series", "season": -1, "episode": 1},
            {"id": "r2", "user_id": "acc-1", "profile_id": 1, "content_id": "kitsu:20", "content_type": "series", "season": 1, "episode": 1},
        ]
        uploaded = []

        async def fake_push(_token, _idx, batch):
            uploaded.extend(row.copy() for row in batch)

        checkpoint = Mock()
        result = PushResult()
        with (
            patch.object(nuvio_user_auth, "access_token", AsyncMock(return_value="tok")),
            patch.object(nuvio_api, "profiles", AsyncMock(return_value=[profile])),
            patch.object(nuvio_api, "watched_cursor", AsyncMock(return_value=1)),
            patch.object(nuvio_api, "watched_page", AsyncMock(return_value=rows)),
            patch.object(nuvio_api, "push_watched", AsyncMock(side_effect=fake_push)),
        ):
            await nuvio_watched_push.push(
                grant, [(show_x, 0), (show_y, 0)], before_write=Mock(), checkpoint=checkpoint, result=result,
            )

        self.assertFalse(result.partial)
        self.assertFalse(result.retry)
        self.assertEqual([r["content_id"] for r in uploaded], ["kitsu:20"])
        self.assertEqual([r["episode"] for r in uploaded], [2])
        checkpoint.assert_called_once_with({"20": 2})
        self.assertEqual([item["id"] for item in result.skipped_items], ["10"])

    async def test_mismatched_user_or_profile_still_returns_none(self):
        grant = {"account_id": "acc-1", "profile_id": "prof-1", "profile_index": 1}
        profile = nuvio_api.Profile("prof-1", 1, "Main", True, False)
        show_y = WatchedTitle("20", "series", 2, 12, "Show Y")

        for bad_row in (
            {"id": "r1", "user_id": "other-acc", "profile_id": 1, "content_id": "kitsu:20", "content_type": "series", "season": 1, "episode": 1},
            {"id": "r1", "user_id": "acc-1", "profile_id": 99, "content_id": "kitsu:20", "content_type": "series", "season": 1, "episode": 1},
        ):
            with self.subTest(bad_row=bad_row):
                with (
                    patch.object(nuvio_api, "profiles", AsyncMock(return_value=[profile])),
                    patch.object(nuvio_api, "watched_cursor", AsyncMock(return_value=1)),
                    patch.object(nuvio_api, "watched_page", AsyncMock(return_value=[bad_row])),
                ):
                    snap = await nuvio_watched_push._read_watched(lambda op: op("tok"), grant, {show_y.content_id: show_y.kind})
                self.assertIsNone(snap)


class TestNuvioSeasonZero(unittest.IsolatedAsyncioTestCase):

    async def test_nuvio_season_zero_does_not_mark_show_unsafe(self):
        grant = {"account_id": "acc1", "profile_id": "p1"}
        rows = [
            {"id": "r0", "content_id": "kitsu:1", "content_type": "series", "season": 0, "episode": 1},
            {"id": "r1", "content_id": "kitsu:1", "content_type": "series", "season": 1, "episode": 1},
            {"id": "r2", "content_id": "kitsu:1", "content_type": "series", "season": 1, "episode": 2},
            {"id": "r3", "content_id": "kitsu:1", "content_type": "series", "season": 1, "episode": 3},
        ]
        profile = SimpleNamespace(index=0, id="p1")
        with (
            patch("app.services.nuvio_watched_push.nuvio.profiles", new=AsyncMock(return_value=[profile])),
            patch("app.services.nuvio_watched_push.nuvio_user_auth.linked_profile", return_value=profile),
            patch("app.services.nuvio_watched_push.nuvio.watched_cursor", new=AsyncMock(return_value="c1")),
            patch("app.services.nuvio_watched_push.nuvio.watched_page", new=AsyncMock(return_value=rows)),
        ):
            _, watched, unsafe, _ = await _read_watched(lambda op: op("tok"), grant, {"kitsu:1": "series"})
        self.assertEqual(unsafe, set())
        self.assertEqual(watched, {("kitsu:1", 1), ("kitsu:1", 2), ("kitsu:1", 3)})

        pushed = []
        sent_changes = []
        title = WatchedTitle(kitsu_id="1", kind="series", progress=5, total=5, title="Test Show")
        result = PushResult()

        async def _fake_with_access(_grant, fn):
            return await fn("tok")

        async def _fake_push_watched(_token, _idx, changes):
            sent_changes.extend(changes)

        with (
            patch("app.services.nuvio_watched_push.nuvio_user_auth.with_access", side_effect=_fake_with_access),
            patch("app.services.nuvio_watched_push.nuvio.profiles", new=AsyncMock(return_value=[profile])),
            patch("app.services.nuvio_watched_push.nuvio_user_auth.linked_profile", return_value=profile),
            patch("app.services.nuvio_watched_push.nuvio.watched_cursor", new=AsyncMock(return_value="c1")),
            patch("app.services.nuvio_watched_push.nuvio.watched_page", new=AsyncMock(return_value=rows)),
            patch("app.services.nuvio_watched_push.nuvio.push_watched", side_effect=_fake_push_watched),
        ):
            await nuvio_push(
                grant,
                [(title, 0)],
                before_write=lambda: None,
                checkpoint=lambda d: pushed.append(d),
                result=result,
            )
        self.assertEqual(result.titles_updated, 1)
        self.assertEqual([c["episode"] for c in sent_changes], [4, 5])
        self.assertEqual(pushed[-1].get("1"), 5)

        # Truly malformed row (season="x") still marks the show unsafe
        bad_rows = [
            {"id": "rb", "content_id": "kitsu:1", "content_type": "series", "season": "x", "episode": 1},
            {"id": "r1", "content_id": "kitsu:1", "content_type": "series", "season": 1, "episode": 1},
        ]
        with (
            patch("app.services.nuvio_watched_push.nuvio.profiles", new=AsyncMock(return_value=[profile])),
            patch("app.services.nuvio_watched_push.nuvio_user_auth.linked_profile", return_value=profile),
            patch("app.services.nuvio_watched_push.nuvio.watched_cursor", new=AsyncMock(return_value="c1")),
            patch("app.services.nuvio_watched_push.nuvio.watched_page", new=AsyncMock(return_value=bad_rows)),
        ):
            _, watched_bad, unsafe_bad, _ = await _read_watched(lambda op: op("tok"), grant, {"kitsu:1": "series"})
        self.assertEqual(unsafe_bad, {"kitsu:1"})
        self.assertEqual(watched_bad, set())


class TestNuvioUnreadable(unittest.IsolatedAsyncioTestCase):

    async def test_nuvio_unreadable_history_reports_why(self):
        from app.api import nuvio
        from app.services import nuvio_watched_push

        grant = {"account_id": "acc", "_id": "u1"}
        profile = types.SimpleNamespace(index=1)
        # A server that ignores the page number would otherwise be read until the limit.
        rows = [{"id": str(n), "content_id": "tt1", "content_type": "series", "season": 1, "episode": n}
                for n in range(nuvio.PAGE_SIZE)]
        why = []
        with (
            patch.object(nuvio, "profiles", AsyncMock(return_value=[profile])),
            patch.object(nuvio_watched_push.nuvio_user_auth, "linked_profile", return_value=profile),
            patch.object(nuvio, "watched_cursor", AsyncMock(return_value=5)),
            patch.object(nuvio, "watched_page", AsyncMock(return_value=rows)),
        ):
            self.assertIsNone(await nuvio_watched_push._read_watched(lambda op: op("t"), grant, {"kitsu:1": "series"}, why))
        self.assertEqual(why, ["nuvio_duplicate_page"])
