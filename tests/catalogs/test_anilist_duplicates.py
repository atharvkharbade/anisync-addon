import tests  # noqa: F401  isort: skip

import asyncio
import datetime
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import mongomock

from app.api import anilist as anilist_api
from app.routes.catalog.watchlist import common
from app.routes.catalog.watchlist.combined.fetcher import fetch_combined_tracker_lists
from app.services import db as db_package
from app.services.db import watchlist as saved_lists


def _entry(entry_id, media_id, status, updated, progress=1, episodes=13):
    return {
        "id": entry_id, "mediaId": media_id, "status": status, "updatedAt": updated, "progress": progress,
        "media": {"id": media_id, "idMal": media_id + 1000, "episodes": episodes},
    }


OLD_WATCHING = _entry(2, 70, "CURRENT", 100)
COMPLETED = _entry(1, 70, "COMPLETED", 900, progress=13)
OTHER_WATCHING = _entry(3, 71, "CURRENT", 500)


class FakeAnilist:
    """Answers AniList's list queries from a plain list of entries."""

    def __init__(self, *entries):
        self.entries = list(entries)
        self.id_checks = 0
        self.fail_checks = None
        self.check_delay = 0

    async def __call__(self, token, query, variables=None, timeout=None, *, retry_429=True):
        if query == anilist_api.LIST_ENTRY_IDS_QUERY:
            self.id_checks += 1
            if self.fail_checks:
                return await self.fail_checks()
            await asyncio.sleep(self.check_delay)
        wanted = (variables or {}).get("status")
        rows = {}
        for entry in self.entries:
            if wanted in (None, entry["status"]):
                rows.setdefault(entry["status"], []).append(dict(entry))
        lists = [{"name": status, "entries": entries} for status, entries in rows.items()]
        return {"data": {"MediaListCollection": {"hasNextChunk": False, "lists": lists}}}


class TestOutdatedEntries(unittest.IsolatedAsyncioTestCase):
    async def outdated(self, *entries):
        with patch.object(anilist_api, "_gql", FakeAnilist(*entries)):
            return [item["id"] for item in await anilist_api.get_outdated_duplicate_entries("t", 5)]

    async def test_the_entry_updated_last_counts(self):
        self.assertEqual(await self.outdated(OLD_WATCHING, COMPLETED, OTHER_WATCHING), [2])
        watching_again = {**OLD_WATCHING, "updatedAt": 950}
        self.assertEqual(await self.outdated(watching_again, COMPLETED), [1])

    async def test_completed_wins_a_tie(self):
        tied = {**OLD_WATCHING, "updatedAt": COMPLETED["updatedAt"]}
        self.assertEqual(await self.outdated(tied, COMPLETED), [2])

    async def test_missing_dates_count_as_oldest(self):
        self.assertEqual(await self.outdated({**OLD_WATCHING, "updatedAt": None}, COMPLETED), [2])

    async def test_one_entry_on_several_custom_lists_is_not_a_duplicate(self):
        self.assertEqual(await self.outdated(COMPLETED, {**COMPLETED}, {**COMPLETED}), [])

    async def test_copies_in_different_chunks_are_found(self):
        pages = [
            {"data": {"MediaListCollection": {"hasNextChunk": True, "lists": [{"entries": [OLD_WATCHING]}]}}},
            {"data": {"MediaListCollection": {"hasNextChunk": False, "lists": [{"entries": [COMPLETED]}]}}},
        ]
        with patch.object(anilist_api, "_gql", AsyncMock(side_effect=pages)):
            self.assertEqual(
                await anilist_api.get_outdated_duplicate_entries("t", 5), [{"id": 2, "updatedAt": 100}],
            )

    async def test_an_error_answer_is_not_a_clean_list(self):
        with (
            patch.object(anilist_api, "_gql", AsyncMock(return_value={"errors": [{"message": "x"}], "data": None})),
            self.assertRaises(anilist_api.AnilistAPIError),
        ):
            await anilist_api.get_outdated_duplicate_entries("t", 5)


class TestRowsAndShowPage(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().test
        self.db.users.insert_one({"uid": "u1", "anilist_token": "t", "anilist_id": "5"})
        for target, name, value in (
            (db_package, "db", self.db),
            (db_package, "users_collection", self.db.users),
            (saved_lists, "db", self.db),
            (db_package, "reset_anilist_error_counter", lambda *a, **k: None),
            (saved_lists, "_resolve_user_cache_uids", lambda uid: [uid]),
        ):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def use(self, *entries):
        fake = FakeAnilist(*entries)
        patcher = patch.object(anilist_api, "_gql", fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        return fake

    async def row(self, status="CURRENT"):
        collection = await common.get_cached_anilist_user_anime_list("u1", "t", 5, status)
        return [entry["id"] for row in collection["lists"] for entry in row["entries"]]

    async def recheck(self):
        """Make the check due and load a row, which starts it in the background."""
        self.expire(check=True)
        await self.row()
        await asyncio.sleep(0.05)

    def saved_check(self):
        return self.db.user_watchlist_cache.find_one({"status": "DUPLICATES"})

    def expire(self, *, lists=False, check=False):
        long_ago = datetime.datetime.utcnow() - datetime.timedelta(days=2)
        saved = self.db.user_watchlist_cache
        if lists:
            saved.update_many({"status": {"$ne": "DUPLICATES"}}, {"$set": {"fetched_at": long_ago}})
        if check:
            saved.update_many({"status": "DUPLICATES"}, {"$set": {"check_after": long_ago}})

    async def test_finished_show_leaves_watching_and_stays_in_completed(self):
        self.use(OLD_WATCHING, COMPLETED, OTHER_WATCHING)
        self.assertEqual(await self.row(), [3])
        self.assertEqual(await self.row("COMPLETED"), [1])

    async def test_show_started_again_stays_in_watching(self):
        self.use({**OLD_WATCHING, "updatedAt": 950}, COMPLETED)
        self.assertEqual(await self.row(), [2])
        self.assertEqual(await self.row("COMPLETED"), [])

    async def test_same_show_twice_in_one_row_appears_once(self):
        self.use(OLD_WATCHING, {**OLD_WATCHING, "id": 9, "updatedAt": 300})
        self.assertEqual(await self.row(), [9])

    async def test_combined_row_skips_the_outdated_entry(self):
        self.use(OLD_WATCHING, COMPLETED, OTHER_WATCHING)
        user = {"uid": "u1", "anilist_token": "t", "anilist_id": "5"}
        _, entries, _ = await fetch_combined_tracker_lists(user, "u1", False, True, False, None, "CURRENT", None)
        self.assertEqual([entry["id"] for entry in entries], [3])

    async def test_show_page_uses_the_newer_entry(self):
        self.use({**OLD_WATCHING, "updatedAt": 950}, COMPLETED)
        await self.row("COMPLETED")
        await self.row()
        info = saved_lists.get_user_anime_meta_status("u1", anilist_id="70")
        self.assertEqual((info["status"], info["progress"]), ("current", 1))

    async def test_clean_list_is_checked_once_a_day(self):
        fake = self.use(OTHER_WATCHING)
        await self.row()
        self.expire(lists=True)
        await self.row()
        self.assertEqual(fake.id_checks, 1)
        self.assertGreater(self.saved_check()["check_after"], datetime.datetime.utcnow() + datetime.timedelta(hours=23))
        await self.recheck()
        self.assertEqual(fake.id_checks, 2)

    async def test_entry_updated_after_the_check_shows_at_once(self):
        fake = self.use(OLD_WATCHING, COMPLETED)
        self.assertEqual(await self.row(), [])
        fake.entries[0] = {**OLD_WATCHING, "updatedAt": 950}
        self.expire(lists=True)
        self.assertEqual(await self.row(), [2])

    async def test_deleting_the_newer_entry_brings_the_other_back(self):
        fake = self.use(OLD_WATCHING, COMPLETED)
        self.assertEqual(await self.row(), [])
        fake.entries.pop()
        self.assertLess(self.saved_check()["check_after"], datetime.datetime.utcnow() + datetime.timedelta(minutes=16))
        await self.recheck()
        self.expire(lists=True)
        self.assertEqual(await self.row(), [2])

    async def test_rows_loading_together_check_once(self):
        fake = self.use(OLD_WATCHING, COMPLETED)
        fake.check_delay = 0.05
        rows = await asyncio.gather(*(self.row(status) for status in ("COMPLETED", "CURRENT", "PLANNING", "CURRENT")))
        self.assertEqual(rows, [[1], [], [], []])
        self.assertEqual(fake.id_checks, 1)

    async def test_another_worker_claiming_first_is_waited_for(self):
        fake = self.use(OLD_WATCHING, COMPLETED)
        saved = self.db.user_watchlist_cache
        claim = common._claim_duplicate_check

        def beaten(cache_col, cache_id, user_id):
            self.assertTrue(claim(cache_col, cache_id, user_id))
            asyncio.get_running_loop().call_later(0.05, lambda: saved.update_one(
                {"_id": cache_id}, {"$set": {
                    "data": [{"id": 2, "updatedAt": 100}], "checked": True, "checking_until": datetime.datetime.utcnow(),
                }},
            ))
            return claim(cache_col, cache_id, user_id)

        with patch.object(common, "_claim_duplicate_check", beaten):
            self.assertEqual(await self.row(), [])
        self.assertEqual(fake.id_checks, 0)

    async def test_later_checks_do_not_hold_the_row(self):
        fake = self.use(OLD_WATCHING, COMPLETED)
        await self.row()
        fake.check_delay = 0.3
        self.expire(check=True)
        async with asyncio.timeout(0.2):
            self.assertEqual(await self.row(), [])
        await asyncio.sleep(0.4)
        self.assertEqual(fake.id_checks, 2)
        self.assertLess(self.saved_check()["checking_until"], datetime.datetime.utcnow())

    async def test_a_check_that_died_is_not_waited_for(self):
        fake = self.use(OLD_WATCHING, COMPLETED)
        with patch.object(common, "_DUPLICATES_TIMEOUT_SECONDS", -2):
            self.assertTrue(common._claim_duplicate_check(self.db.user_watchlist_cache, "anilist-duplicates:u1:5", "u1"))
        async with asyncio.timeout(0.15):
            self.assertEqual(await self.row(), [2])
        self.assertEqual(fake.id_checks, 0)
        self.expire(check=True)
        self.assertEqual(await self.row(), [])

    async def test_a_result_that_cannot_be_saved_still_counts(self):
        self.use(OLD_WATCHING, COMPLETED)
        broken = MagicMock()
        broken.update_one.side_effect = RuntimeError("database down")
        self.assertEqual(await common._check_duplicates(broken, "x", "t", 5), [{"id": 2, "updatedAt": 100}])

    async def test_failed_list_stops_the_check(self):
        finished = []

        async def check():
            await asyncio.sleep(0.05)
            finished.append(True)

        self.use(OLD_WATCHING).fail_checks = check

        async def rejected(*_args, **_kwargs):
            await asyncio.sleep(0.01)
            raise anilist_api.AnilistTokenInvalidError("rejected")

        with (
            patch.object(anilist_api, "get_user_anime_list", rejected),
            patch.object(db_package, "handle_invalid_anilist_token") as strike,
            self.assertRaises(anilist_api.AnilistTokenInvalidError),
        ):
            await self.row()
        await asyncio.sleep(0.1)
        self.assertEqual(finished, [])
        now = datetime.datetime.utcnow()
        self.assertLess(self.saved_check()["checking_until"], now)
        self.assertLess(self.saved_check()["check_after"], now)
        strike.assert_called_once()

    async def test_an_old_answer_is_not_kept_for_days(self):
        self.use(OLD_WATCHING, COMPLETED)
        await self.row()
        self.assertLess(self.saved_check()["expires_at"], datetime.datetime.utcnow() + datetime.timedelta(hours=2))

    async def test_failed_check_keeps_the_row_and_the_last_answer(self):
        async def broken():
            raise RuntimeError("down")

        fake = self.use(OLD_WATCHING, OTHER_WATCHING)
        fake.fail_checks = broken
        self.assertEqual(await self.row(), [2, 3])
        self.assertEqual(await self.row(), [2, 3])
        self.assertEqual(fake.id_checks, 1)

        fake.fail_checks = None
        fake.entries.append(COMPLETED)
        await self.recheck()
        self.assertEqual(await self.row(), [3])
        fake.fail_checks = broken
        await self.recheck()
        self.assertEqual(await self.row(), [3])

    async def test_slow_check_does_not_hold_the_row(self):
        async def slow():
            await asyncio.sleep(30)

        fake = self.use(OLD_WATCHING, COMPLETED)
        fake.fail_checks = slow
        with patch.object(common, "_DUPLICATES_TIMEOUT_SECONDS", 0.05):
            async with asyncio.timeout(5):
                self.assertEqual(await self.row(), [2])


if __name__ == "__main__":
    unittest.main()
