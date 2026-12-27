import tests  # noqa: F401  isort: skip

import datetime as dt
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import mongomock

from app.api import stremio
from app.api import stremio as stremio_api
from app.lib.watched_bitfield import (
    InvalidWatchedField,
    WatchedField,
    add_watched,
    construct_with_videos,
    parse,
    serialize,
)
from app.services import stremio_renewal, stremio_watched_push, watched_push
from app.services.episode_skip import SkipOptions
from app.services.watched_titles import PushResult, WatchedTitle, pending_titles

GRANT = {"auth_key": "key"}
SERIES = WatchedTitle("7", "series", 3, 6, "Series", aliases=("mal:17",))
VIDEOS = [f"kitsu:7:{episode}" for episode in range(1, 7)]


class TestWatchedBitField(unittest.TestCase):
    def test_core_round_trip_and_empty_vectors(self):
        videos = [f"tt2934286:1:{episode}" for episode in range(1, 10)]
        fixture = "tt2934286:1:5:5:eJyTZwAAAEAAIA=="
        self.assertEqual(serialize(construct_with_videos(parse(fixture, 9), videos), videos), fixture)
        self.assertEqual(serialize(b"", []), "undefined:1:eJwDAAAAAAE=")
        self.assertTrue(serialize(b"\0", videos[:1]).startswith(f"{videos[0]}:1:"))

    def test_offsets_missing_anchor_and_bits_outside_range(self):
        positive = WatchedField(VIDEOS[2], 4, b"\x06")
        self.assertEqual(construct_with_videos(positive, VIDEOS), b"\x03")
        self.assertEqual(construct_with_videos(positive, VIDEOS, for_write=True), b"\x03")
        self.assertEqual(construct_with_videos(WatchedField("missing", 1, b"\x01"), VIDEOS), b"\x00")
        lossy_low = WatchedField(VIDEOS[2], 4, b"\x01")
        lossy_high = WatchedField(VIDEOS[2], 2, b"\x20")
        for field in (lossy_low, lossy_high, WatchedField(VIDEOS[0], 1, b"\x80")):
            with self.assertRaises(InvalidWatchedField):
                construct_with_videos(field, VIDEOS, for_write=True)
        with self.assertRaises(InvalidWatchedField):
            parse("kitsu:7:1:1:eJwDAAAAAAE", 6)

    def test_realigns_shifted_bleach_bitmap_on_write(self):
        from app.lib.watched_bitfield import add_watched

        videos = [f"kitsu:244:{ep}" for ep in range(1, 367)]
        bleach_watched = "kitsu:244:34:33:eJxjYGBoYGTABgALsACC"
        updated = add_watched(bleach_watched, videos, 0, 5)
        self.assertIsNotNone(updated)
        aligned = construct_with_videos(parse(updated, len(videos)), videos)
        # Original bits for episodes 33 & 34 (indices 32 & 33) stay set alongside newly added 1..5.
        for ep_index in (0, 1, 2, 3, 4, 32, 33):
            self.assertTrue(aligned[ep_index // 8] & (1 << (ep_index % 8)))


def item(key="mal:17", kind="series", watched=None):
    return {
        "_id": key, "_mtime": "2020-01-01T00:00:00Z", "type": kind, "name": "Keep",
        "removed": False, "temp": False, "unknown": {"keep": None},
        "state": {"watched": watched, "timeOffset": 1234, "timesWatched": 0, "flaggedWatched": 0, "extra": []},
    }


class TestStremioWatched(unittest.IsolatedAsyncioTestCase):
    async def push(self, pending, metadata, reads, *, options=None):
        with (
            patch.object(stremio, "datastore_meta_library", AsyncMock(side_effect=[(entry, set()) for entry in metadata])),
            patch.object(stremio, "datastore_get_library", AsyncMock(side_effect=reads)) as get,
            patch.object(stremio, "datastore_put_library", AsyncMock()) as put,
        ):
            result, checkpoint, guard = PushResult(), Mock(), Mock()
            await stremio_watched_push.push(
                GRANT, pending, checkpoint=checkpoint, before_write=guard, result=result, options=options,
            )
        return result, checkpoint, guard, get, put

    async def test_alias_is_reread_and_merged_without_touching_playback(self):
        old = item()
        fresh = {**item(watched=serialize(b"\x21", VIDEOS)), "name": "Changed since GET"}
        result, checkpoint, guard, get, put = await self.push(
            [(SERIES, 1)], [{"mal:17": 1}], [[old], [fresh]], options=SkipOptions(),
        )
        get.assert_awaited_with("key", ids=["mal:17"])
        guard.assert_called_once()
        written = put.await_args.args[1][0]
        self.assertEqual(parse(written["state"]["watched"], 6).values, b"\x27")
        self.assertNotEqual(written["_mtime"], fresh["_mtime"])
        self.assertEqual({**written, "_mtime": fresh["_mtime"], "state": {
            **written["state"], "watched": fresh["state"]["watched"],
        }}, fresh)
        self.assertEqual(result.written, 1)
        checkpoint.assert_called_once_with({"7": 3})

    async def test_metadata_completeness_refetch_includes_other(self):
        other = item("other-id", "other")
        watched = item(watched=serialize(b"\x07", VIDEOS))
        result, checkpoint, _, get, put = await self.push(
            [(SERIES, 0)], [{"mal:17": 1, "other-id": 2}], [[watched], [other], [watched]],
        )
        self.assertEqual(get.await_args_list[1].kwargs, {"ids": ["other-id"]})
        put.assert_not_awaited()
        self.assertFalse(result.partial)
        checkpoint.assert_called_once_with({"7": 3})

    async def test_foreign_and_disappeared_items_are_left_alone(self):
        foreign = item(watched=serialize(b"\x01", ["foreign:1"]))
        for fresh in ([foreign], []):
            result, checkpoint, _, _, put = await self.push([(SERIES, 0)], [{"mal:17": 1}], [[foreign], fresh])
            self.assertTrue(result.partial)
            put.assert_not_awaited()
            checkpoint.assert_not_called()

    async def test_movie_counter_and_removed_temporary_creation(self):
        movie = WatchedTitle("8", "movie", 1, 1, "Film")
        original = item("kitsu:8", "movie")
        result, checkpoint, _, get, put = await self.push(
            [(SERIES, 0), (movie, 0)], [{"kitsu:8": 1}, {"kitsu:8": 1}], [[original], [original]],
        )
        self.assertEqual(get.await_args.kwargs["ids"], ["kitsu:7", "kitsu:8", "mal:17"])
        new, changed = put.await_args.args[1]
        self.assertTrue(new["removed"] and new["temp"])
        self.assertEqual(new["state"]["timeOffset"], 0)
        self.assertEqual(changed["state"], {**original["state"], "timesWatched": 1, "watched": "kitsu:8:1:eJxjBAAAAgAC"})
        self.assertEqual(result.written, 2)
        checkpoint.assert_called_once_with({"7": 3, "8": "movie"})

    async def test_hiding_skips_existing_and_new_series_but_writes_the_movie(self):
        movie = WatchedTitle("8", "movie", 1, 1, "Film")
        new_series = WatchedTitle("9", "series", 2, 6, "New series")
        film = item("kitsu:8", "movie")
        for options in (SkipOptions(filler=True), SkipOptions(mixed=True), SkipOptions(recap=True)):
            with self.subTest(options=options):
                result, checkpoint, _, get, put = await self.push(
                    [(SERIES, 0), (new_series, 0), (movie, 0)],
                    [{"mal:17": 1, "kitsu:8": 1}], [[item(), film], [film]], options=options,
                )
                get.assert_awaited_with("key", ids=["kitsu:8"])
                self.assertEqual([payload["_id"] for payload in put.await_args.args[1]], ["kitsu:8"])
                self.assertEqual(result.skipped_hidden_episodes, {"7", "9"})
                self.assertTrue(result.partial)
                checkpoint.assert_called_once_with({"8": "movie"})

    async def test_only_hidden_series_never_reaches_the_library_or_checkpoint(self):
        result, checkpoint, guard, get, put = await self.push(
            [(SERIES, 0)], [], [], options=SkipOptions(filler=True),
        )
        self.assertEqual(result.skipped_hidden_episodes, {"7"})
        checkpoint.assert_not_called()
        guard.assert_not_called()
        get.assert_not_awaited()
        put.assert_not_awaited()

    async def test_watched_movie_gets_missing_checkmark_bit_once(self):
        movie = WatchedTitle("8", "movie", 1, 1, "Film")
        counted = item("kitsu:8", "movie")
        counted["state"]["timesWatched"] = 2
        result, _, _, _, put = await self.push([(movie, 0)], [{"kitsu:8": 1}], [[counted], [counted]])
        self.assertEqual(put.await_args.args[1][0]["state"]["timesWatched"], 2)
        self.assertEqual(put.await_args.args[1][0]["state"]["watched"], "kitsu:8:1:eJxjBAAAAgAC")
        done = {**counted, "state": {**counted["state"], "watched": "kitsu:8:1:eJxjBAAAAgAC"}}
        result, _, _, _, put = await self.push([(movie, 0)], [{"kitsu:8": 1}], [[done], [done]])
        put.assert_not_awaited()

    async def test_future_mtime_defers_without_advancing(self):
        future = {**item(), "_mtime": "2099-01-01T00:00:00Z"}
        result, checkpoint, _, _, put = await self.push([(SERIES, 0)], [{"mal:17": 1}], [[future], [future]])
        self.assertTrue(result.partial and result.retry)
        checkpoint.assert_not_called()
        put.assert_not_awaited()

    async def test_api_shapes_and_success_validation(self):
        with patch.object(stremio, "_post", AsyncMock(side_effect=[[["id", 1650000000000]], [], {"success": 1}])) as post:
            self.assertEqual(await stremio.datastore_meta_library("key"), ({"id": 1650000000000}, set()))
            await stremio.datastore_get_library("key", ids=["id"])
            with self.assertRaises(stremio.StremioError):
                await stremio.datastore_put_library("key", [{"_id": "id"}])
        self.assertEqual(post.await_args_list[1].args, (
            "datastoreGet", {"authKey": "key", "collection": "libraryItem", "ids": ["id"], "all": False},
        ))


class TestStremioDuplicateAndLegacyEntries(unittest.IsolatedAsyncioTestCase):
    """A show saved under several of its own ids, and specials once
    played as a single video, were skipped on every pass instead of synced."""

    push = TestStremioWatched.push

    def copy(self, key, *, removed, watched=None):
        return {**item(key, watched=watched), "removed": removed}

    async def test_single_active_copy_is_updated_and_removed_alias_left_alone(self):
        kitsu, mal = self.copy("kitsu:7", removed=False), self.copy("mal:17", removed=True)
        result, checkpoint, _, get, put = await self.push(
            [(SERIES, 0)], [{"kitsu:7": 1, "mal:17": 1}], [[kitsu, mal], [kitsu]],
        )
        self.assertEqual(get.await_args.kwargs["ids"], ["kitsu:7"])
        (written,) = put.await_args.args[1]
        self.assertEqual(written["_id"], "kitsu:7")
        self.assertEqual(result.skipped_foreign, 0)
        checkpoint.assert_called_once_with({"7": 3})

    async def test_all_removed_copies_prefer_the_kitsu_entry(self):
        kitsu, mal = self.copy("kitsu:7", removed=True), self.copy("mal:17", removed=True)
        _, _, _, _, put = await self.push([(SERIES, 0)], [{"kitsu:7": 1, "mal:17": 1}], [[kitsu, mal], [kitsu]])
        self.assertEqual([row["_id"] for row in put.await_args.args[1]], ["kitsu:7"])

    async def test_two_active_copies_or_no_kitsu_copy_still_skip(self):
        anilist_series = WatchedTitle("7", "series", 3, 6, "Series", aliases=("mal:17", "anilist:27"))
        cases = [
            (SERIES, [self.copy("kitsu:7", removed=False), self.copy("mal:17", removed=False)]),
            (anilist_series, [self.copy("mal:17", removed=True), self.copy("anilist:27", removed=True)]),
        ]
        for title, library in cases:
            meta = {row["_id"]: 1 for row in library}
            result, checkpoint, _, _, put = await self.push([(title, 0)], [meta], [library])
            self.assertEqual(result.skipped_foreign, 1)
            put.assert_not_awaited()
            checkpoint.assert_not_called()

    async def test_alias_shared_by_two_titles_still_skips(self):
        other = WatchedTitle("9", "series", 1, 2, "Other", aliases=("mal:17",))
        library = [self.copy("kitsu:7", removed=False)]
        result, _, _, _, put = await self.push([(SERIES, 0), (other, 0)], [{"kitsu:7": 1}], [library])
        self.assertEqual(result.skipped_foreign, 2)
        put.assert_not_awaited()

    async def test_special_played_as_one_video_counts_as_episode_one(self):
        special = WatchedTitle("48003", "series", 1, 1, "Special")
        legacy = item("kitsu:48003", watched="kitsu:48003:1:eJxjBAAAAgAC")
        legacy["state"]["video_id"] = "kitsu:48003"
        legacy["state"]["timesWatched"] = 1
        result, checkpoint, _, _, put = await self.push(
            [(special, 0)], [{"kitsu:48003": 1}], [[legacy], [legacy]],
        )
        # Episode 1 was already watched under the bare id: re-anchored, nothing new to write.
        put.assert_not_awaited()
        self.assertEqual(result.skipped_foreign, 0)
        checkpoint.assert_called_once_with({"48003": 1})

    async def test_bare_last_video_with_no_watched_field_is_written(self):
        special = WatchedTitle("50399", "series", 1, 1, "More")
        legacy = item("kitsu:50399", watched="")
        legacy["state"]["video_id"] = "kitsu:50399"
        _, checkpoint, _, _, put = await self.push([(special, 0)], [{"kitsu:50399": 1}], [[legacy], [legacy]])
        (written,) = put.await_args.args[1]
        self.assertEqual(parse(written["state"]["watched"], 1).values, b"\x01")
        self.assertEqual(written["state"]["video_id"], "kitsu:50399")
        checkpoint.assert_called_once_with({"50399": 1})

    async def test_empty_undefined_movie_field_is_treated_as_empty(self):
        movie = WatchedTitle("13940", "movie", 1, 1, "Film")
        legacy = item("kitsu:13940", "movie", watched="undefined:1:eJwDAAAAAAE=")
        legacy["state"]["timesWatched"] = 1
        _, checkpoint, _, _, put = await self.push([(movie, 0)], [{"kitsu:13940": 1}], [[legacy], [legacy]])
        (written,) = put.await_args.args[1]
        self.assertEqual(written["state"]["watched"], "kitsu:13940:1:eJxjBAAAAgAC")
        checkpoint.assert_called_once_with({"13940": "movie"})

    async def test_unknown_anchor_with_watched_bits_still_skips(self):
        special = WatchedTitle("48003", "series", 1, 1, "Special")
        odd = item("kitsu:48003", watched="kitsu:99999:1:eJxjBAAAAgAC")
        result, _, _, _, put = await self.push([(special, 0)], [{"kitsu:48003": 1}], [[odd], [odd]])
        self.assertEqual(result.skipped_foreign, 1)
        put.assert_not_awaited()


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


class TestStremioRetry(unittest.IsolatedAsyncioTestCase):
    async def test_retry_after_invalid_key_starts_with_fresh_result(self):
        db = mongomock.MongoClient()["anisync_a11"]
        uid = "stremio_user_a11"
        col = db.get_collection("stremio_grants")
        col.insert_one({
            "_id": uid,
            "link_id": "link-1",
            "auth_key": "old-key",
            "watched_sync_enabled": True,
            "watched_consent": "consent-1",
            "watched_request": 1,
            "watched_due_at": datetime.now(UTC) - timedelta(seconds=10),
        })

        attempts = 0

        async def fake_sync(_provider, _grant, _mode, result, _before_write, on_progress=None, clock=None):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                # Two titles were written and checkpointed before the key expired mid-push.
                result.written = 4
                result.titles_updated = 2
                result.record_updated(WatchedTitle("1", "series", 2, 12, "Show A"), "Episodes 1-2")
                result.record_updated(WatchedTitle("2", "series", 2, 12, "Show B"), "Episodes 1-2")
                result.partial = True
                result.retry = True
                result.skipped_foreign = 2
                raise stremio_api.InvalidKey()
            result.titles = 3
            result.written += 1
            result.titles_updated += 1
            result.record_updated(WatchedTitle("3", "series", 1, 12, "Show C"), "Episode 1")
            result.record_synced(WatchedTitle("1", "series", 2, 12, "Show A"))
            result.skipped_foreign += 1

        finished = {}

        def fake_finish(provider, grant, mode, result, status):
            finished["status"] = status
            finished["result"] = result

        with (
            patch.object(watched_push, "grants", return_value=col),
            patch.object(watched_push, "_sync", side_effect=fake_sync),
            patch.object(watched_push, "renew_write_lease", return_value=True),
            patch.object(watched_push, "_finish", side_effect=fake_finish),
            patch("app.services.stremio_renewal.renew_stremio_session", AsyncMock(return_value="new-key")),
        ):
            await watched_push._run_claimed(uid, "stremio", "watched-push:stremio:" + uid, "owner-1")

        self.assertEqual(attempts, 2)
        self.assertEqual(finished["status"], "ok")
        self.assertFalse(finished["result"].partial)
        self.assertFalse(finished["result"].retry)
        self.assertEqual(finished["result"].skipped_foreign, 1)
        # Writes from before the key renewal still count in the summary.
        self.assertEqual(finished["result"].written, 5)
        self.assertEqual(finished["result"].titles_updated, 3)
        self.assertEqual([item["id"] for item in finished["result"].updated_items], ["1", "2", "3"])
        statuses = {item["id"]: item["status"] for item in finished["result"].checked_items}
        self.assertEqual(statuses, {"1": "updated", "2": "updated", "3": "updated"})


class TestStremioInvalidKey(unittest.IsolatedAsyncioTestCase):
    async def _run_invalid_key_case(self, sync_side_effect, renewal_return):
        db = mongomock.MongoClient().test
        grants_col = db.get_collection("stremio_grants")
        grant = {
            "_id": "stremio_u1",
            "link_id": "l1",
            "account_id": "acc1",
            "auth_key": "bad-key",
            "watched_consent": True,
            "watched_sync_enabled": True,
            "watched_due_at": dt.datetime.now(dt.UTC) - dt.timedelta(minutes=1),
            "watched_request": "req1",
        }
        grants_col.insert_one(grant)

        with (
            patch.object(watched_push, "grants", return_value=grants_col),
            patch.object(watched_push, "renew_write_lease", return_value=True),
            patch.object(watched_push, "_sync", AsyncMock(side_effect=sync_side_effect)),
            patch.object(watched_push, "expire") as expire_mock,
            patch.object(watched_push, "account_lock", return_value=MagicMock(__enter__=MagicMock(), __exit__=MagicMock(return_value=False))),
            patch.object(stremio_renewal, "renew_stremio_session", AsyncMock(return_value=renewal_return)),
        ):
            await watched_push._run_claimed("stremio_u1", "stremio", "k", "owner")

        saved = grants_col.find_one({"_id": "stremio_u1"})
        expire_mock.assert_called_once()
        self.assertEqual(saved["watched_sync_status"], "failed")
        self.assertNotIn("watched_bypass", saved)
        self.assertNotIn("watched_due_at", saved)

    async def test_invalid_key_expires_even_when_sync_already_set_retry(self):
        async def fail_first(_provider, _grant, _mode, result, _before_write, **_kwargs):
            result.retry = True
            result.reasons.add("metadata_pending")
            raise stremio.InvalidKey()

        await self._run_invalid_key_case(fail_first, None)

        calls = 0

        async def fail_both(_provider, _grant, _mode, result, _before_write, **_kwargs):
            nonlocal calls
            calls += 1
            result.retry = True
            result.reasons.add("metadata_pending")
            raise stremio.InvalidKey()

        await self._run_invalid_key_case(fail_both, "new-key")
        self.assertEqual(calls, 2)
