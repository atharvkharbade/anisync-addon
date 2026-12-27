import tests  # noqa: F401  isort: skip

import unittest
from unittest.mock import AsyncMock, Mock, patch

from app.api import stremio
from app.lib.watched_bitfield import (
    InvalidWatchedField,
    WatchedField,
    construct_with_videos,
    parse,
    serialize,
)
from app.services import stremio_watched_push
from app.services.episode_skip import SkipOptions
from app.services.watched_titles import PushResult, WatchedTitle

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
