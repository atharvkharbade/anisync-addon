"""One entry listed twice in a Stremio library must not stop the rest from syncing."""
import tests  # noqa: F401  isort: skip

import unittest
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx

from app.api import stremio
from app.services import resume_sync, stremio_watched_push
from app.services.watched_titles import PushResult, WatchedTitle

SERIES = WatchedTitle("7", "series", 3, 6, "Series", aliases=("mal:17",))
OTHER = WatchedTitle("8", "series", 2, 6, "Other")
FILM = "tt99990001"


def item(key, offset=0, kind="series"):
    return {
        "_id": key, "_mtime": "2020-01-01T00:00:00Z", "type": kind, "name": "Keep", "removed": False, "temp": False,
        "state": {"watched": None, "timeOffset": offset, "timesWatched": 0, "flaggedWatched": 0},
    }


class TestDoubledEntry(unittest.IsolatedAsyncioTestCase):
    async def run_push(self, library, pending):
        """Stremio's side: both calls list every copy, and a read by id returns every copy too."""
        async def post(path, payload):
            if path == "datastoreMeta":
                return [[entry["_id"], 1577836800000 + n] for n, entry in enumerate(library)]
            if path == "datastoreGet":
                return [dict(e) for e in library if payload["all"] or e["_id"] in payload["ids"]]
            self.assertEqual(path, "datastorePut")
            self.saved += payload["changes"]
            return {"success": True}

        self.saved = []
        result, self.checkpoint = PushResult(), Mock()
        with patch.object(stremio, "_post", post):
            await stremio_watched_push.push(
                {"auth_key": "key"}, pending, checkpoint=self.checkpoint, before_write=Mock(), result=result,
            )
        return result

    async def test_unrelated_double_does_not_stop_the_sync(self):
        result = await self.run_push(
            [item(FILM, 97, "movie"), item(FILM, 0, "movie"), item("kitsu:7")], [(SERIES, 0), (OTHER, 0)],
        )
        # One existing show and one new one, so both library reads are covered.
        self.assertEqual({entry["_id"] for entry in self.saved}, {"kitsu:7", "kitsu:8"})
        self.assertEqual(result.written, 2)
        self.assertFalse(result.partial)
        self.assertFalse(result.retry)

    async def test_doubled_show_is_skipped_and_the_others_sync(self):
        for doubled in ("kitsu:7", "mal:17"):
            with self.subTest(doubled):
                result = await self.run_push(
                    [item(doubled, 5), item(doubled), item("kitsu:8")], [(SERIES, 0), (OTHER, 0)],
                )
                self.assertEqual([entry["_id"] for entry in self.saved], ["kitsu:8"])
                self.assertEqual(result.skipped_foreign, 1)
                self.assertTrue(result.partial)
                self.assertFalse(result.retry)
                self.checkpoint.assert_called_once()
                self.assertEqual(set(self.checkpoint.call_args.args[0]), {"8"})
                self.assertIn(stremio_watched_push.LISTED_TWICE, repr(result))

    async def test_show_doubled_after_the_first_read_is_not_written(self):
        reads = AsyncMock(side_effect=[[item("kitsu:7")], [item("kitsu:7", 5), item("kitsu:7")]])
        with (
            patch.object(stremio, "datastore_meta_library", AsyncMock(return_value=({"kitsu:7": 1}, set()))),
            patch.object(stremio, "datastore_get_library", reads),
            patch.object(stremio, "datastore_put_library", AsyncMock()) as put,
        ):
            result, checkpoint = PushResult(), Mock()
            await stremio_watched_push.push(
                {"auth_key": "key"}, [(SERIES, 0)], checkpoint=checkpoint, before_write=Mock(), result=result,
            )
        put.assert_not_called()
        checkpoint.assert_not_called()
        self.assertEqual(result.skipped_foreign, 1)

    async def test_double_only_in_the_id_list_is_not_written(self):
        for listed in ("kitsu:7", "mal:17"):
            for found in ([item("kitsu:7"), item("mal:17")], [item("kitsu:7")] if listed == "kitsu:7" else [item("mal:17")]):
                with (
                    self.subTest(listed, found=len(found)),
                    patch.object(stremio, "_post", AsyncMock(side_effect=[
                        [[entry["_id"], 1] for entry in found] + [[listed, 2]], found,
                    ])) as post,
                ):
                    result = PushResult()
                    await stremio_watched_push.push(
                        {"auth_key": "key"}, [(SERIES, 0)], checkpoint=Mock(), before_write=Mock(), result=result,
                    )
                    self.assertEqual(post.await_count, 2)
                    self.assertEqual(result.skipped_foreign, 1)

    async def test_new_show_doubled_in_the_id_list_before_saving_is_not_written(self):
        post = AsyncMock(side_effect=[[], [], [["kitsu:8", 1], ["kitsu:8", 2]], [item("kitsu:8")]])
        with patch.object(stremio, "_post", post):
            result = PushResult()
            await stremio_watched_push.push(
                {"auth_key": "key"}, [(OTHER, 0)], checkpoint=Mock(), before_write=Mock(), result=result,
            )
        self.assertNotIn("datastorePut", [call.args[0] for call in post.await_args_list])
        self.assertEqual(result.skipped_foreign, 1)

    async def test_double_found_in_one_batch_is_remembered_in_the_next(self):
        post = AsyncMock(side_effect=[
            [["kitsu:7", 1]], [item("kitsu:7")],
            [["kitsu:7", 1], ["kitsu:7", 2]], [], {"success": True},
            [item("kitsu:7")],
        ])
        result = PushResult()
        with patch.object(stremio, "_post", post), patch.object(stremio_watched_push, "CHUNK_SIZE", 1):
            await stremio_watched_push.push(
                {"auth_key": "key"}, [(OTHER, 0), (SERIES, 0)], checkpoint=Mock(), before_write=Mock(), result=result,
            )
        saves = [call.args[1]["changes"] for call in post.await_args_list if call.args[0] == "datastorePut"]
        self.assertEqual([[entry["_id"] for entry in changes] for changes in saves], [["kitsu:8"]])
        self.assertEqual(result.skipped_foreign, 1)

    async def test_entries_missing_from_the_full_read_can_be_doubled(self):
        result = PushResult()
        with patch.object(stremio, "_post", AsyncMock(side_effect=[
            [["kitsu:7", 1]], [], [item("kitsu:7", 5), item("kitsu:7")],
        ])):
            await stremio_watched_push.push(
                {"auth_key": "key"}, [(SERIES, 0)], checkpoint=Mock(), before_write=Mock(), result=result,
            )
        self.assertEqual(result.skipped_foreign, 1)

    async def test_doubled_reason_wins_when_shows_share_an_alias(self):
        twin = WatchedTitle("9", "series", 2, 6, "Twin", aliases=("mal:17",))
        result = await self.run_push([item("mal:17", 5), item("mal:17")], [(SERIES, 0), (twin, 0)])
        self.assertEqual(self.saved, [])
        self.assertNotIn("Conflicting library ID", repr(result))

    async def test_continue_watching_saves_and_clears_nothing_on_a_double(self):
        pair, one = [item("kitsu:7", 5), item("kitsu:7")], [item("kitsu:7", 5)]
        ids, now = SimpleNamespace(kitsu_id="7"), datetime.now(UTC)
        record = {"_id": "x", "video_id": None, "position_ms": 5}

        def save():
            return resume_sync._push_stremio("u", {"auth_key": "key"}, {}, ids, (), 1, 60000, 1200000, now, now)

        def clear():
            return resume_sync._clear_stremio("u", {"auth_key": "key"}, ids, (), record, "kitsu:7:1", False)

        # The middle case only becomes doubled between the two reads of one save.
        for run, reads in ((save, [pair]), (save, [one, pair]), (clear, [pair])):
            with (
                self.subTest(run.__name__, reads=len(reads)),
                patch.object(stremio, "datastore_get_library", AsyncMock(side_effect=reads)),
                patch.object(stremio, "datastore_put_library", AsyncMock()) as put,
                patch.object(resume_sync, "store", Mock(utc_now=Mock(return_value=now))),
            ):
                with self.assertRaises(resume_sync._NonRetryableSkip) as caught:
                    await run()
                self.assertEqual(caught.exception.reason, "stremio_listed_twice")
                put.assert_not_called()

    async def test_broken_entries_still_stop_the_sync(self):
        for bad in ([["", 1]], [["a", -1]], [["a", "1"]], [["a"]], {}):
            with self.subTest(bad), patch.object(stremio, "_post", AsyncMock(return_value=bad)):
                with self.assertRaises(stremio.StremioError) as caught:
                    await stremio.datastore_meta_library("key")
                self.assertEqual(stremio.error_reason(caught.exception), "error:StremioError:library_list_shape")

    def test_continue_watching_never_picks_a_doubled_entry(self):
        with self.assertRaises(resume_sync._NonRetryableSkip) as caught:
            resume_sync._pick_stremio_copy("7", [item("kitsu:7", 5), item("kitsu:7")], ("mal:17",))
        self.assertEqual(caught.exception.reason, "stremio_listed_twice")
        self.assertEqual(resume_sync._pick_stremio_copy("7", [item("kitsu:7", 5)], ())[0], "kitsu:7")

    async def test_log_reason_names_the_failed_check(self):
        client = Mock()
        with patch.object(stremio, "get_client", return_value=client):
            for reply, reason in (
                (AsyncMock(side_effect=httpx.ReadTimeout("secret")), "error:StremioError:network"),
                (AsyncMock(return_value=httpx.Response(502, text="secret")), "error:StremioError:http_502"),
                (AsyncMock(return_value=httpx.Response(200, json={"x": "secret"})), "error:StremioError:no_result"),
                (AsyncMock(return_value=httpx.Response(401, json={})), "error:InvalidKey"),
            ):
                client.post = reply
                with self.assertRaises(stremio.StremioError) as caught:
                    await stremio.datastore_meta_library("key")
                self.assertEqual(stremio.error_reason(caught.exception), reason)
        self.assertEqual(stremio.error_reason(ValueError("secret")), "error:ValueError")


if __name__ == "__main__":
    unittest.main()
