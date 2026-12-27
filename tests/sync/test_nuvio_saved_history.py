import tests  # noqa: F401  isort: skip

import unittest
from unittest.mock import AsyncMock, patch

import mongomock

from app.api import nuvio as nuvio_api
from app.services import nuvio_watched_push as push_mod

GRANT = {"_id": "u1", "account_id": "acc-1", "profile_id": "p1", "profile_index": 1}
PROFILE = nuvio_api.Profile(id="p1", index=1, name="Main", uses_primary_addons=False, locked=False)
KINDS = {"kitsu:7442": "series", "kitsu:29": "movie"}


def _row(cid, season, episode, ctype="series"):
    return {"content_id": cid, "content_type": ctype, "season": season, "episode": episode,
            "user_id": "acc-1", "profile_id": 1}


class TestNuvioDeltaRead(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.col = mongomock.MongoClient()["t"]["nuvio_watched_snapshots"]
        self.patches = [
            patch.object(push_mod, "_snapshots", return_value=self.col),
            patch.object(nuvio_api, "profiles", AsyncMock(return_value=[PROFILE])),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    async def _read(self, *, pages=(), cursor=5, delta=(), resync=None):
        page_mock = AsyncMock(side_effect=[list(p) for p in pages] or [[]])
        delta_mock = AsyncMock(side_effect=[list(d) for d in delta] or [[]])
        with patch.object(nuvio_api, "watched_page", page_mock), \
                patch.object(nuvio_api, "watched_cursor", AsyncMock(return_value=cursor)), \
                patch.object(nuvio_api, "watched_delta", delta_mock):
            out = await push_mod._read_watched(lambda op: op("tok"), GRANT, KINDS, [], resync=resync)
        return out, page_mock, delta_mock

    async def test_first_read_is_full_and_saved(self):
        (idx, watched, unsafe, whole), pages, delta = await self._read(
            pages=[[_row("kitsu:7442", 1, 1), _row("tt123", 1, 1), _row("kitsu:29", None, None, "movie")]])
        self.assertEqual(watched, {("kitsu:7442", 1), ("kitsu:29", 1)})
        self.assertEqual(pages.await_count, 1)
        self.assertEqual(delta.await_count, 0)
        saved = self.col.find_one({})
        self.assertEqual(saved["cursor"], 5)
        self.assertEqual(len(saved["rows"]), 2)  # non-AniSync rows aren't kept

    async def test_next_read_uses_only_changes(self):
        await self._read(pages=[[_row("kitsu:7442", 1, 1), _row("kitsu:7442", 1, 2)]])
        events = [
            {"event_id": 6, "operation": "upsert", **_row("kitsu:7442", 1, 3)},
            {"event_id": 7, "operation": "delete", **_row("kitsu:7442", 1, 1)},
        ]
        (_, watched, _, _), pages, delta = await self._read(delta=[events])
        self.assertEqual(pages.await_count, 0)
        self.assertEqual(delta.await_args.args[2], 5)
        self.assertEqual(watched, {("kitsu:7442", 2), ("kitsu:7442", 3)})
        self.assertEqual(self.col.find_one({})["cursor"], 7)

    async def test_resync_always_reads_everything(self):
        await self._read(pages=[[_row("kitsu:7442", 1, 1)]])
        (_, watched, _, _), pages, delta = await self._read(pages=[[_row("kitsu:7442", 1, 4)]], resync="r1")
        self.assertEqual(pages.await_count, 1)
        self.assertEqual(delta.await_count, 0)
        self.assertEqual(watched, {("kitsu:7442", 4)})

    async def test_odd_change_falls_back_to_full_read(self):
        await self._read(pages=[[_row("kitsu:7442", 1, 1)]])
        (_, watched, _, _), pages, _ = await self._read(
            pages=[[_row("kitsu:7442", 1, 9)]], delta=[[{"event_id": 3, "operation": "upsert", **_row("kitsu:7442", 1, 2)}]])
        self.assertEqual(pages.await_count, 1)
        self.assertEqual(watched, {("kitsu:7442", 9)})

    async def test_other_profile_falls_back_to_full_read(self):
        await self._read(pages=[[_row("kitsu:7442", 1, 1)]])
        self.col.update_many({}, {"$set": {"profile": 2}})
        _, pages, delta = await self._read(pages=[[_row("kitsu:7442", 1, 1)]])
        self.assertEqual(pages.await_count, 1)
        self.assertEqual(delta.await_count, 0)

    async def test_full_page_of_changes_reads_the_next_page(self):
        await self._read(pages=[[]])
        first = [{"event_id": 6 + i, "operation": "upsert", **_row("kitsu:7442", 1, i + 1)} for i in range(nuvio_api.DELTA_LIMIT)]
        second = [{"event_id": 6 + nuvio_api.DELTA_LIMIT, "operation": "upsert", **_row("kitsu:29", None, None, "movie")}]
        (_, watched, _, _), pages, delta = await self._read(delta=[first, second])
        self.assertEqual(delta.await_count, 2)
        self.assertEqual(pages.await_count, 0)
        self.assertIn(("kitsu:29", 1), watched)
        self.assertEqual(len(watched), nuvio_api.DELTA_LIMIT + 1)


class TestNuvioSnapshotProfileLookup(unittest.TestCase):
    def test_load_snapshot_selects_active_profile_document(self):
        from app.services import nuvio_watched_push

        col = mongomock.MongoClient()["anisync_nuvio_snap"]["nuvio_watched_snapshots"]
        grant = {"_id": "u1", "account_id": "acc1"}
        with patch.object(nuvio_watched_push, "_snapshots", return_value=col):
            nuvio_watched_push._save_snapshot(grant, 1, 10, {("kitsu:1", 1, 1): "series"})
            nuvio_watched_push._save_snapshot(grant, 2, 25, {("kitsu:2", 1, 1): "series"})
            snap1 = nuvio_watched_push._load_snapshot(grant, 1)
            snap2 = nuvio_watched_push._load_snapshot(grant, 2)
        self.assertEqual(snap1["profile"], 1)
        self.assertEqual(snap1["cursor"], 10)
        self.assertEqual(snap2["profile"], 2)
        self.assertEqual(snap2["cursor"], 25)
