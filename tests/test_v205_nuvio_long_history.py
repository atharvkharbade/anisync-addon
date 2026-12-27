"""Nuvio histories past 20,000 rows: paging, changes during the read, time, and what happens when it can't be read."""
import tests  # noqa: F401  isort: skip

import asyncio
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import mongomock

from app.api import nuvio
from app.services import nuvio_watched_push as push_mod
from app.services import watched_push as wp
from app.services.db.playback_grants import LinkConflict
from app.services.watched_titles import PushResult

GRANT = {"_id": "u1", "account_id": "acc", "link_id": "l1", "watched_consent": "c"}
PROFILE = nuvio.Profile(id="p1", index=1, name="Main", uses_primary_addons=False, locked=False)


def row(n, cid=None):
    return {"content_id": cid or f"tt{n}", "content_type": "series", "season": 1, "episode": n + 1}


class FakeNuvio:
    """Newest first, offset pages, and an event log, like the real service."""

    def __init__(self, rows):
        self.rows, self.events, self.cursor = list(rows), [], 100
        self.page_calls, self.on_page = [], {}

    def add(self, item):
        self.rows.insert(0, item)
        self.cursor += 1
        self.events.append({"event_id": self.cursor, "operation": "upsert", **item})

    def remove(self, index):
        item = self.rows.pop(index)
        self.cursor += 1
        self.events.append({"event_id": self.cursor, "operation": "delete", **item})

    async def page(self, _token, _index, page):
        self.page_calls.append(page)
        size = nuvio.PAGE_SIZE
        out = self.rows[(page - 1) * size:page * size]
        hook = self.on_page.pop(len(self.page_calls), None)
        if hook:
            hook()
        return out

    async def get_cursor(self, *_):
        return self.cursor

    async def delta(self, _token, _index, since):
        return [e for e in self.events if e["event_id"] > since][:nuvio.DELTA_LIMIT]


class ReadBase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.col = mongomock.MongoClient()["t"]["s"]
        for p in (
            patch.object(push_mod, "_snapshots", return_value=self.col),
            patch.object(push_mod, "RETRY_PAUSE", 0),
            patch.object(push_mod, "_full_reads", asyncio.Semaphore(2)),
            patch.object(nuvio, "profiles", AsyncMock(return_value=[PROFILE])),
            patch.object(push_mod.nuvio_user_auth, "linked_profile", return_value=PROFILE),
        ):
            p.start()
            self.addCleanup(p.stop)

    async def read(self, fake, *, call=None, page=None, **kw):
        why = []
        with (
            patch.object(nuvio, "watched_page", side_effect=page or fake.page),
            patch.object(nuvio, "watched_cursor", side_effect=fake.get_cursor),
            patch.object(nuvio, "watched_delta", side_effect=fake.delta),
        ):
            out = await push_mod._read_watched(call or (lambda op: op("tok")), GRANT, {"kitsu:1": "series"}, why, **kw)
        return out, why


class TestLongHistory(ReadBase):
    async def test_sizes_up_to_the_limit(self):
        self.assertEqual(nuvio.PAGE_SIZE, 900)
        for total in (0, 899, 900, 1800, 19_999, 20_000, 20_001, 200_000):
            with self.subTest(total=total):
                self.col.delete_many({})
                fake = FakeNuvio([row(n) for n in range(total - 1)] + ([row(0, "kitsu:1")] if total else []))
                out, why = await self.read(fake)
                self.assertEqual(why, [])
                self.assertEqual(out[1], {("kitsu:1", 1)} if total else set())

    async def test_one_over_the_limit_is_too_long(self):
        out, why = await self.read(FakeNuvio([row(n) for n in range(200_001)]))
        self.assertIsNone(out)
        self.assertEqual(why, ["nuvio_history_too_long"])
        self.assertEqual(self.col.count_documents({}), 0)

    async def test_watching_during_the_read_is_kept(self):
        fake = FakeNuvio([row(n) for n in range(2000)] + [row(0, "kitsu:1")])
        fake.on_page[1] = lambda: fake.add(row(6, "kitsu:1"))
        out, why = await self.read(fake)
        self.assertEqual((out[1], why), ({("kitsu:1", 1), ("kitsu:1", 7)}, []))
        self.assertEqual(self.col.find_one({})["cursor"], 101)

    async def test_removal_during_the_read_reads_again_so_nothing_is_skipped(self):
        # The kitsu row is first on page 2; removing a page-1 row pulls it onto the page already read.
        fake = FakeNuvio([row(n) for n in range(900)] + [row(0, "kitsu:1")] + [row(n) for n in range(900, 1000)])
        fake.on_page[1] = lambda: fake.remove(5)
        out, why = await self.read(fake)
        self.assertEqual((out[1], why), ({("kitsu:1", 1)}, []))
        self.assertEqual(fake.page_calls, [1, 2, 1, 2])

    async def test_row_given_an_older_date_reads_again(self):
        dated = [{**row(n), "watched_at": 10_000 - n} for n in range(900)] + [{**row(0, "kitsu:1"), "watched_at": 50}]
        fake = FakeNuvio(dated + [{**row(n), "watched_at": 40} for n in range(900, 1000)])

        def redate():
            item = fake.rows.pop(5)
            fake.rows.append({**item, "watched_at": 1})
            fake.cursor += 1
            fake.events.append({"event_id": fake.cursor, "operation": "upsert", **fake.rows[-1]})

        fake.on_page[1] = redate
        out, _ = await self.read(fake)
        self.assertEqual(out[1], {("kitsu:1", 1)})
        self.assertEqual(fake.page_calls, [1, 2, 1, 2])

    async def test_time_also_covers_the_changes_at_the_end(self):
        fake = FakeNuvio([row(n) for n in range(10)])
        fake.on_page[1] = lambda: fake.add(row(6, "kitsu:1"))
        long_read = MagicMock()
        long_read.tick.side_effect = [True, True, False]
        out, why = await self.read(fake, long_read=long_read)
        self.assertIsNone(out)
        self.assertEqual(why, ["nuvio_read_timeout"])
        self.assertEqual(self.col.count_documents({}), 0)

    async def test_removals_in_both_reads_give_up_without_saving(self):
        fake = FakeNuvio([row(n) for n in range(1000)])
        fake.on_page[1] = fake.on_page[3] = lambda: fake.remove(5)
        out, why = await self.read(fake)
        self.assertIsNone(out)
        self.assertEqual(why, ["nuvio_history_changed"])
        self.assertEqual(self.col.count_documents({}), 0)

    async def test_one_failed_page_is_asked_again(self):
        fake = FakeNuvio([row(n) for n in range(5000)])
        failed = []

        async def flaky(token, index, page):
            if page == 5 and not failed:
                failed.append(page)
                raise nuvio.RequestTimeout()
            return await fake.page(token, index, page)

        out, _ = await self.read(fake, page=flaky)
        self.assertIsNotNone(out)
        self.assertEqual(fake.page_calls, [1, 2, 3, 4, 5, 6])

    async def test_expired_login_repeats_one_page(self):
        fake = FakeNuvio([row(n) for n in range(5000)])
        tokens = {"now": "old"}

        async def call(op):
            try:
                return await op(tokens["now"])
            except nuvio.InvalidSession:
                tokens["now"] = "new"
                return await op("new")

        async def page(token, index, number):
            if number == 5 and token == "old":
                raise nuvio.InvalidSession()
            return await fake.page(token, index, number)

        out, _ = await self.read(fake, call=call, page=page)
        self.assertIsNotNone(out)
        self.assertEqual(fake.page_calls, [1, 2, 3, 4, 5, 6])

    async def test_rejected_login_on_the_saved_copy_does_not_read_everything(self):
        fake = FakeNuvio([row(0, "kitsu:1")])
        await self.read(fake)
        fake.page_calls.clear()
        fake.delta = AsyncMock(side_effect=nuvio.InvalidSession())
        with self.assertRaises(nuvio.InvalidSession):
            await self.read(fake)
        self.assertEqual(fake.page_calls, [])

    async def test_lower_server_page_cap_is_noticed(self):
        fake = FakeNuvio([row(n) for n in range(2000)])

        async def capped(_t, _i, page):
            return fake.rows[(page - 1) * 500:page * 500]

        out, why = await self.read(fake, page=capped)
        self.assertIsNone(out)
        self.assertEqual(why, ["nuvio_page_short"])

    async def test_resync_reads_everything_only_once(self):
        fake = FakeNuvio([row(n) for n in range(1000)])
        await self.read(fake)
        fake.page_calls.clear()
        await self.read(fake, resync="r1")
        self.assertEqual(fake.page_calls, [1, 2])
        await self.read(fake)  # an episode update in between keeps the mark
        await self.read(fake, resync="r1")
        self.assertEqual(fake.page_calls, [1, 2])
        await self.read(fake, resync="r2")
        self.assertEqual(fake.page_calls, [1, 2, 1, 2])

    async def test_waiting_account_uses_only_a_saved_copy(self):
        fake = FakeNuvio([row(0, "kitsu:1")])
        out, why = await self.read(fake, allow_full=False)
        self.assertIsNone(out)
        self.assertEqual((why, fake.page_calls), (["nuvio_history_waiting"], []))
        await self.read(fake)
        out, why = await self.read(fake, allow_full=False)
        self.assertEqual((out[1], why), ({("kitsu:1", 1)}, []))

    async def test_out_of_time_and_places_are_given_back(self):
        fake = FakeNuvio([row(n) for n in range(5000)])
        long_read = MagicMock()
        long_read.tick.side_effect = [True, True, False]
        out, why = await self.read(fake, long_read=long_read)
        self.assertIsNone(out)
        self.assertEqual((why, fake.page_calls), (["nuvio_read_timeout"], [1, 2]))
        long_read.restart.side_effect = [None, LinkConflict()]
        with self.assertRaises(LinkConflict):
            await self.read(fake, long_read=long_read)
        self.assertEqual(push_mod._full_reads._value, 2)

    async def test_third_reader_waits_without_losing_its_time(self):
        await push_mod._full_reads.acquire()
        await push_mod._full_reads.acquire()
        fake, long_read = FakeNuvio([row(0, "kitsu:1")]), MagicMock()
        with patch.object(push_mod, "WAIT_BEAT", 0.01):
            task = asyncio.create_task(self.read(fake, long_read=long_read))
            await asyncio.sleep(0.05)
            self.assertEqual(fake.page_calls, [])
            self.assertGreater(long_read.restart.call_count, 1)
            push_mod._full_reads.release()
            out, _ = await task
        self.assertIsNotNone(out)
        long_read.done.assert_called_once()


class TestLongReadClock(unittest.IsolatedAsyncioTestCase):
    async def test_time_beats_and_what_is_left(self):
        loop = asyncio.get_running_loop()
        beats = []
        async with asyncio.timeout(100) as clock:
            read = wp._LongRead(clock, lambda: beats.append(1))
            read.restart()
            self.assertGreater(clock.when() - loop.time(), wp.FULL_READ_SECONDS)
            self.assertTrue(read.tick())
            self.assertEqual(len(beats), 1)
            read._next_beat = 0
            self.assertTrue(read.tick())
            self.assertEqual(len(beats), 2)
            read._ends = 0
            self.assertFalse(read.tick())
            read.done()
            self.assertAlmostEqual(clock.when() - loop.time(), 100, delta=2)
        self.assertLess(wp.READ_BEAT * 4, wp.LEASE_SECONDS)


class TestUnreadableHistory(unittest.TestCase):
    def setUp(self):
        self.col = mongomock.MongoClient()["t"]["g"]
        for p in (
            patch.object(wp, "grants", return_value=self.col),
            patch.object(wp, "consent_scope", side_effect=lambda g: {"_id": g["_id"]}),
            patch.object(wp, "account_lock", MagicMock()),
        ):
            p.start()
            self.addCleanup(p.stop)

    def finish(self, mode, reasons=(), history_read=False, **grant):
        self.col.delete_many({})
        self.col.insert_one({"_id": "u1", **grant})
        before = self.col.find_one({"_id": "u1"})
        bad = bool(reasons)
        wp._finish("nuvio", before, mode, PushResult(partial=bad, retry=bad, reasons=set(reasons), history_read=history_read), "partial" if bad else "ok")
        return self.col.find_one({"_id": "u1"})

    def hours(self, value):
        return round((wp._date(value) - datetime.now(UTC)).total_seconds() / 3600)

    def test_resync_that_cannot_be_read_waits_a_day_and_frees_new_episodes(self):
        for reason in wp.READ_LIMITS:
            with self.subTest(reason=reason):
                doc = self.finish("full", [reason], watched_full="t", watched_failures=3)
                self.assertEqual(doc["watched_sync_reason"], reason)
                self.assertEqual(self.hours(doc["watched_full_after"]), 24)
                self.assertNotIn("watched_failures", doc)
                self.assertEqual(wp.fresh_progress(doc)["state"], "queued")
                self.assertEqual(wp._pick_mode(doc, datetime.now(UTC)), "poll")
                self.assertLessEqual(wp._date(doc["watched_due_at"]), datetime.now(UTC))

    def test_no_saved_copy_keeps_the_message_and_sleeps_until_the_next_read(self):
        after = datetime.now(UTC) + timedelta(hours=20)
        doc = self.finish("poll", ["nuvio_history_waiting"], watched_full="t", watched_full_after=after,
                          watched_read_after=after, watched_sync_reason="nuvio_history_too_long")
        self.assertEqual(doc["watched_sync_reason"], "nuvio_history_too_long")
        for field in ("watched_due_at", "watched_poll_at", "watched_full_after"):
            self.assertEqual(self.hours(doc[field]), 20)

    def test_saved_copy_run_clears_the_message_and_still_wakes_for_the_resync(self):
        after = datetime.now(UTC) + timedelta(hours=20)
        doc = self.finish("poll", history_read=True, watched_full="t", watched_full_after=after, watched_read_after=after,
                          watched_sync_reason="nuvio_history_too_long", watched_due_at=datetime.now(UTC))
        self.assertNotIn("watched_sync_reason", doc)
        self.assertIn("watched_full", doc)
        self.assertEqual(self.hours(doc["watched_due_at"]), 20)

    def test_run_with_nothing_to_mark_keeps_the_message(self):
        doc = self.finish("poll", watched_sync_reason="nuvio_history_too_long")
        self.assertEqual(doc["watched_sync_reason"], "nuvio_history_too_long")

    def test_successful_resync_clears_everything(self):
        doc = self.finish("full", watched_full="t", watched_read_after=datetime.now(UTC), watched_sync_reason="nuvio_read_timeout")
        for field in ("watched_full", "watched_full_after", "watched_read_after", "watched_sync_reason"):
            self.assertNotIn(field, doc)

    def test_other_failures_keep_their_backoff(self):
        doc = self.finish("full", ["nuvio_history_changed"], watched_full="t")
        self.assertEqual(doc["watched_failures"], 1)
        self.assertNotIn("watched_read_after", doc)

    def test_status_has_the_reason(self):
        status = wp.get_sync_status("nuvio", {"watched_synced_at": datetime.now(UTC), "watched_sync_reason": "nuvio_read_timeout"})
        self.assertEqual(status["last"]["reason"], "nuvio_read_timeout")


class TestMessages(unittest.TestCase):
    def test_note_and_stage(self):
        source = open("templates/playback_accounts.html", encoding="utf-8").read()
        from jinja2 import Environment
        macro = source[:source.index("{%- endmacro %}") + len("{%- endmacro %}")]
        note = Environment(autoescape=True).from_string(macro + "{{ watched_note_text('partial', {}, 'nuvio', none, reason) }}")
        self.assertIn("too long for AniSync to read", note.render(reason="nuvio_history_too_long"))
        self.assertIn("in time", note.render(reason="nuvio_read_timeout"))
        self.assertIn("Partially synced", note.render(reason=None))
        self.assertEqual(source.count("Reading your Nuvio watch history."), 2)


if __name__ == "__main__":
    unittest.main()
