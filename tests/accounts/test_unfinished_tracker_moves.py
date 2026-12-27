import tests  # noqa: F401  isort: skip

import asyncio
import threading
import unittest
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock, patch

import mongomock

from app.api import kitsu as kitsu_api
from app.routes.auth import helpers as auth_helpers
from app.routes.auth import tracker_transfers
from app.services import db as root_db
from app.services.db import kitsu_grants, playback_grants, write_leases
from app.services.db import users as db_users


def _naive_utc_now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


class TestUnfinishedTrackerMoves(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = mongomock.MongoClient()["anisync_b1"]
        self.users = self.db.get_collection("users")
        self.transfers = self.db.get_collection(tracker_transfers.TRANSFERS)
        self.winner_uid = "winner_b1_secret"
        self.loser_uid = "loser_b1_secret"

        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        for mod in (root_db, db_users, auth_helpers, tracker_transfers, playback_grants, kitsu_grants, write_leases):
            if hasattr(mod, "db"):
                self.stack.enter_context(patch.object(mod, "db", self.db))
        for mod in (db_users, playback_grants, kitsu_grants):
            if hasattr(mod, "users_collection"):
                self.stack.enter_context(patch.object(mod, "users_collection", self.users))
        self.stack.enter_context(patch.object(tracker_transfers, "schedule_simkl_revocation"))

        self.kitsu_leases: list[str] = []

        def fake_claim_kitsu(key, owner=None, ttl=None):
            self.kitsu_leases.append(key)
            return f"kitsu-lease:{key}"

        self.stack.enter_context(patch.object(tracker_transfers, "claim_kitsu_lease", side_effect=fake_claim_kitsu))
        self.stack.enter_context(patch.object(tracker_transfers, "release_kitsu_lease"))
        self.stack.enter_context(patch.object(kitsu_grants, "claim_kitsu_lease", side_effect=fake_claim_kitsu))
        self.stack.enter_context(patch.object(kitsu_grants, "release_kitsu_lease"))

    def _seed_nuvio_move_accounts(self):
        self.users.insert_one({
            "_id": self.winner_uid,
            "uid": self.winner_uid,
            "anilist_id": "al-win",
            "anilist_token": "tok-al-win",
            "manifest_token": "tok-win",
        })
        self.users.insert_one({
            "_id": self.loser_uid,
            "uid": self.loser_uid,
            "mal_id": "77",
            "mal_access_token": "tok-mal-loser",
            "manifest_token": "tok-loser",
        })
        self.db.get_collection(playback_grants.AUTHORITY).insert_one({
            "_id": self.winner_uid,
            "ids": {"anilist": "al-win"},
        })
        self.db.get_collection(playback_grants.AUTHORITY).insert_one({
            "_id": self.loser_uid,
            "ids": {"mal": "77"},
        })
        self.db.get_collection("nuvio_user_grants").insert_one({
            "_id": self.loser_uid,
            "identity": "nuv-1",
            "link_id": "nl-old",
            "login_enabled": True,
            "refresh_token": "enc:old-rt",
        })
        winner = self.users.find_one({"uid": self.winner_uid})
        loser = self.users.find_one({"uid": self.loser_uid})
        claim = {
            "_id": "claim-nuv-1",
            "provider": "nuvio",
            "tracker_id": "nuv-1",
            "fields": {"refresh_token": "enc:fresh-rt"},
        }
        keys = {
            tracker_transfers.tracker_identity_key("nuvio", "nuv-1"),
            tracker_transfers.tracker_identity_key("anilist", "al-win"),
            tracker_transfers.tracker_identity_key("mal", "77"),
        }
        return claim, winner, loser, keys

    def _seed_kitsu_keep_accounts(self):
        self.users.insert_one({
            "_id": self.winner_uid,
            "uid": self.winner_uid,
            "anilist_id": "al-win",
            "anilist_token": "tok-al-win",
            "manifest_token": "tok-win",
        })
        self.users.insert_one({
            "_id": self.loser_uid,
            "uid": self.loser_uid,
            "kitsu_user_id": "555",
            "kitsu_link_id": "kl-old",
            "manifest_token": "tok-loser",
        })
        self.db.get_collection(playback_grants.AUTHORITY).insert_one({
            "_id": self.winner_uid,
            "ids": {"anilist": "al-win"},
        })
        self.db.get_collection("kitsu_user_grants").insert_one({
            "_id": self.loser_uid,
            "link_id": "kl-old",
            **kitsu_grants.token_fields(kitsu_api.grant_fields({
                "access_token": "tok-kitsu-old",
                "refresh_token": "ref-kitsu-old",
                "expires_in": 3600,
            })),
        })
        winner = self.users.find_one({"uid": self.winner_uid})
        loser = self.users.find_one({"uid": self.loser_uid})
        claim = {
            "_id": "claim-kitsu-1",
            "provider": "kitsu",
            "tracker_id": "555",
            "fields": {
                "profile": {"id": "555", "username": "kuser", "avatar": ""},
                "fields": kitsu_api.grant_fields({
                    "access_token": "tok-kitsu-new",
                    "refresh_token": "ref-kitsu-new",
                    "expires_in": 3600,
                }),
            },
        }
        keys = {
            tracker_transfers.tracker_identity_key("kitsu", "555"),
            tracker_transfers.tracker_identity_key("anilist", "al-win"),
        }
        return claim, winner, loser, keys

    def test_prepare_transfer_sets_naive_utc_created_at(self):
        claim, winner, loser, keys = self._seed_nuvio_move_accounts()
        before = _naive_utc_now() - timedelta(seconds=1)
        job = tracker_transfers.prepare_transfer(claim, winner, loser, "move", {}, keys)
        after = _naive_utc_now() + timedelta(seconds=1)
        stored = self.transfers.find_one({"_id": job["_id"]})
        self.assertIsInstance(stored["created_at"], datetime)
        self.assertIsNone(stored["created_at"].tzinfo)
        self.assertGreaterEqual(stored["created_at"], before)
        self.assertLessEqual(stored["created_at"], after)

    def test_stale_transfer_is_finished_matching_normal_completion(self):
        # Run a normal completion in a separate DB to compare final state.
        claim, winner, loser, keys = self._seed_nuvio_move_accounts()
        job = tracker_transfers.prepare_transfer(claim, winner, loser, "move", {}, keys)
        self.transfers.update_one(
            {"_id": job["_id"]},
            {"$set": {"created_at": _naive_utc_now() - timedelta(seconds=600)}},
        )

        finished = tracker_transfers.resume_stale_transfers(older_than_seconds=300)
        self.assertEqual(finished, 1)
        self.assertIsNone(self.transfers.find_one({"_id": job["_id"]}))
        self.assertIsNone(self.db.get_collection("nuvio_user_grants").find_one({"_id": self.loser_uid}))
        winner_grant = self.db.get_collection("nuvio_user_grants").find_one({"_id": self.winner_uid})
        self.assertIsNotNone(winner_grant)
        self.assertEqual(winner_grant["identity"], "nuv-1")
        self.assertEqual(winner_grant["refresh_token"], "enc:fresh-rt")
        # Loser still keeps its unrelated MAL tracker after a move.
        self.assertEqual(self.users.find_one({"uid": self.loser_uid})["mal_id"], "77")
        self.assertEqual(self.users.find_one({"uid": self.winner_uid})["anilist_id"], "al-win")

    async def test_sweep_revokes_discarded_simkl_grant_on_event_loop(self):
        from app.services import simkl_auth

        claim, winner, loser, keys = self._seed_kitsu_keep_accounts()
        job = tracker_transfers.prepare_transfer(claim, winner, loser, "keep", {}, keys)
        self.transfers.update_one({"_id": job["_id"]}, {"$unset": {"created_at": ""}})
        loop_thread = threading.current_thread()
        scheduled = []

        def fake_resume_job(current, transfers):
            # complete_transfer discards the loser's Simkl v2 grant from inside the worker thread.
            tracker_transfers.schedule_simkl_revocation("simkl_rt_old", "not-a-v2-token")
            return True

        fake_app = Mock()
        fake_app.add_background_task.side_effect = lambda func, tokens: scheduled.append(
            (threading.current_thread(), set(tokens)),
        )
        with (
            patch.object(tracker_transfers, "_resume_transfer_job", side_effect=fake_resume_job),
            patch.object(simkl_auth, "current_app", fake_app),
            # setUp mocks this out; the test needs the real collect-then-schedule behaviour.
            patch.object(tracker_transfers, "schedule_simkl_revocation", simkl_auth.schedule_simkl_revocation),
        ):
            finished = await tracker_transfers.run_stale_transfer_sweep(300)

        self.assertEqual(finished, 1)
        self.assertEqual(scheduled, [(loop_thread, {"simkl_rt_old"})])

    def test_legacy_job_without_created_at_is_treated_as_stale(self):
        claim, winner, loser, keys = self._seed_kitsu_keep_accounts()
        job = tracker_transfers.prepare_transfer(claim, winner, loser, "keep", {}, keys)
        self.transfers.update_one({"_id": job["_id"]}, {"$unset": {"created_at": ""}})

        finished = tracker_transfers.resume_stale_transfers(older_than_seconds=300)
        self.assertEqual(finished, 1)
        self.assertIsNone(self.transfers.find_one({"_id": job["_id"]}))
        # Kitsu transfer must lock both winner and loser Kitsu leases.
        self.assertIn(f"link:{self.winner_uid}", self.kitsu_leases)
        self.assertIn(f"link:{self.loser_uid}", self.kitsu_leases)
        # Loser deleted, winner now owns Kitsu 555.
        self.assertIsNone(self.users.find_one({"uid": self.loser_uid}))
        updated_winner = self.users.find_one({"uid": self.winner_uid})
        self.assertEqual(updated_winner["kitsu_user_id"], "555")
        self.assertIsNotNone(self.db.get_collection("kitsu_user_grants").find_one({"_id": self.winner_uid}))

    def test_young_job_is_left_alone(self):
        claim, winner, loser, keys = self._seed_nuvio_move_accounts()
        job = tracker_transfers.prepare_transfer(claim, winner, loser, "move", {}, keys)

        finished = tracker_transfers.resume_stale_transfers(older_than_seconds=300)
        self.assertEqual(finished, 0)
        self.assertIsNotNone(self.transfers.find_one({"_id": job["_id"]}))
        self.assertIsNotNone(self.db.get_collection("nuvio_user_grants").find_one({"_id": self.loser_uid}))
        self.assertIsNone(self.db.get_collection("nuvio_user_grants").find_one({"_id": self.winner_uid}))

    def test_sweep_skips_when_signin_holds_identity_lock(self):
        claim, winner, loser, keys = self._seed_nuvio_move_accounts()
        job = tracker_transfers.prepare_transfer(claim, winner, loser, "move", {}, keys)
        self.transfers.update_one(
            {"_id": job["_id"]},
            {"$set": {"created_at": _naive_utc_now() - timedelta(seconds=600)}},
        )
        identity_key = tracker_transfers.tracker_identity_key("nuvio", "nuv-1")

        with (
            playback_grants.account_lock(identity_key, database=self.db),
            self.assertLogs("anisync.auth", level="WARNING") as logs,
            patch.object(tracker_transfers, "complete_transfer", wraps=tracker_transfers.complete_transfer) as complete_spy,
        ):
            finished = tracker_transfers.resume_stale_transfers(older_than_seconds=300)

        self.assertEqual(finished, 0)
        complete_spy.assert_not_called()
        # Job is preserved for the next run.
        self.assertIsNotNone(self.transfers.find_one({"_id": job["_id"]}))
        # Logged warning uses hashed uids, never raw uids.
        joined = "\n".join(logs.output)
        self.assertIn("LinkConflict", joined)
        self.assertNotIn(self.winner_uid, joined)
        self.assertNotIn(self.loser_uid, joined)
        self.assertIn(playback_grants.identity_digest(self.winner_uid)[:12], joined)
        self.assertIn(playback_grants.identity_digest(self.loser_uid)[:12], joined)

        # Once the sign-in releases the lock, the next sweep finishes the transfer.
        self.assertEqual(tracker_transfers.resume_stale_transfers(older_than_seconds=300), 1)
        self.assertIsNone(self.transfers.find_one({"_id": job["_id"]}))

    def test_conflict_logs_warning_and_preserves_job(self):
        claim, winner, loser, keys = self._seed_nuvio_move_accounts()
        job = tracker_transfers.prepare_transfer(claim, winner, loser, "move", {}, keys)
        self.transfers.update_one(
            {"_id": job["_id"]},
            {"$set": {"created_at": _naive_utc_now() - timedelta(seconds=600)}},
        )

        with (
            patch.object(tracker_transfers, "complete_transfer", side_effect=auth_helpers.TrackerAccountConflict()),
            self.assertLogs("anisync.auth", level="WARNING") as logs,
        ):
            finished = tracker_transfers.resume_stale_transfers(older_than_seconds=300)

        self.assertEqual(finished, 0)
        self.assertIsNotNone(self.transfers.find_one({"_id": job["_id"]}))
        joined = "\n".join(logs.output)
        self.assertIn("TrackerAccountConflict", joined)
        self.assertNotIn(self.winner_uid, joined)
        self.assertNotIn(self.loser_uid, joined)

    def test_concurrent_sweeps_only_one_does_work(self):
        claim, winner, loser, keys = self._seed_nuvio_move_accounts()
        job = tracker_transfers.prepare_transfer(claim, winner, loser, "move", {}, keys)
        self.transfers.update_one(
            {"_id": job["_id"]},
            {"$set": {"created_at": _naive_utc_now() - timedelta(seconds=600)}},
        )

        entered = threading.Event()
        release = threading.Event()
        orig_complete = tracker_transfers.complete_transfer
        calls = 0

        def blocking_complete(current):
            nonlocal calls
            calls += 1
            entered.set()
            release.wait(timeout=5)
            return orig_complete(current)

        results = []

        def run_sweep():
            results.append(tracker_transfers.resume_stale_transfers(older_than_seconds=300))

        with patch.object(tracker_transfers, "complete_transfer", side_effect=blocking_complete):
            t1 = threading.Thread(target=run_sweep)
            t1.start()
            self.assertTrue(entered.wait(timeout=5))

            t2 = threading.Thread(target=run_sweep)
            t2.start()
            t2.join(timeout=5)
            self.assertFalse(t2.is_alive())

            release.set()
            t1.join(timeout=5)
            self.assertFalse(t1.is_alive())

        self.assertEqual(calls, 1)
        self.assertEqual(sorted(results), [0, 1])
        self.assertIsNone(self.transfers.find_one({"_id": job["_id"]}))
        # Lease was released after the sweep finished.
        self.assertIsNone(
            self.db.get_collection("tracker_write_leases").find_one({"_id": tracker_transfers._SWEEP_LEASE_KEY})
        )

    async def test_periodic_sweep_runs_in_thread_and_cancels_cleanly(self):
        loop = asyncio.get_running_loop()
        main_thread = threading.current_thread()
        ran = asyncio.Event()
        worker_threads = []

        def fake_resume(*, older_than_seconds=300, revocations=None):
            worker_threads.append(threading.current_thread())
            loop.call_soon_threadsafe(ran.set)
            return 0

        with patch.object(tracker_transfers, "resume_stale_transfers", side_effect=fake_resume) as mock_resume:
            task = asyncio.create_task(tracker_transfers.sweep_stale_transfers(interval_seconds=0.01))
            await asyncio.wait_for(ran.wait(), timeout=2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            mock_resume.assert_called()
            self.assertTrue(worker_threads)
            self.assertNotEqual(worker_threads[0], main_thread)

    def test_unexpected_exception_or_malformed_job_does_not_stop_next_job(self):
        # Insert a malformed stale job (missing winner/loser) before a valid stale job.
        self.transfers.insert_one({
            "_id": "bad-job",
            "provider": "mal",
            "action": "keep",
            "created_at": _naive_utc_now() - timedelta(seconds=600),
        })
        claim, winner, loser, keys = self._seed_nuvio_move_accounts()
        good_job = tracker_transfers.prepare_transfer(claim, winner, loser, "move", {}, keys)
        self.transfers.update_one(
            {"_id": good_job["_id"]},
            {"$set": {"created_at": _naive_utc_now() - timedelta(seconds=600)}},
        )

        with self.assertLogs("anisync.auth", level="ERROR"):
            finished = tracker_transfers.resume_stale_transfers(older_than_seconds=300)

        self.assertEqual(finished, 1)
        self.assertIsNone(self.transfers.find_one({"_id": good_job["_id"]}))
        self.assertIsNotNone(self.db.get_collection("nuvio_user_grants").find_one({"_id": self.winner_uid}))
        # Malformed job is not dropped.
        self.assertIsNotNone(self.transfers.find_one({"_id": "bad-job"}))

    def test_job_deleted_before_reread_under_locks_is_not_completed_or_counted(self):
        claim, winner, loser, keys = self._seed_nuvio_move_accounts()
        job = tracker_transfers.prepare_transfer(claim, winner, loser, "move", {}, keys)
        self.transfers.update_one(
            {"_id": job["_id"]},
            {"$set": {"created_at": _naive_utc_now() - timedelta(seconds=600)}},
        )

        orig_locks = tracker_transfers.transfer_locks

        def deleting_locks(*args, **kwargs):
            self.transfers.delete_one({"_id": job["_id"]})
            return orig_locks(*args, **kwargs)

        with (
            patch.object(tracker_transfers, "transfer_locks", side_effect=deleting_locks),
            patch.object(tracker_transfers, "complete_transfer") as complete_spy,
        ):
            finished = tracker_transfers.resume_stale_transfers(older_than_seconds=300)

        self.assertEqual(finished, 0)
        complete_spy.assert_not_called()

    async def test_periodic_sweep_keeps_looping_after_error(self):
        loop = asyncio.get_running_loop()
        second_run = asyncio.Event()
        calls = 0

        def flaky_resume(*, older_than_seconds=300, revocations=None):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("transient db error")
            loop.call_soon_threadsafe(second_run.set)
            return 0

        with (
            patch.object(tracker_transfers, "resume_stale_transfers", side_effect=flaky_resume),
            self.assertLogs("anisync.auth", level="ERROR"),
        ):
            task = asyncio.create_task(tracker_transfers.sweep_stale_transfers(interval_seconds=0.01))
            await asyncio.wait_for(second_run.wait(), timeout=2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        self.assertGreaterEqual(calls, 2)

    def test_lease_lost_mid_sweep_stops_remaining_jobs(self):
        claim1, winner1, loser1, keys1 = self._seed_nuvio_move_accounts()
        job1 = tracker_transfers.prepare_transfer(claim1, winner1, loser1, "move", {}, keys1)
        self.transfers.update_one(
            {"_id": job1["_id"]},
            {"$set": {"created_at": _naive_utc_now() - timedelta(seconds=600)}},
        )
        # Insert a second stale job that should not be touched once the lease is lost.
        self.transfers.insert_one({
            "_id": "second-job",
            "action": "move",
            "keys": ["tracker:second"],
            "winner": {"_id": "w2", "uid": "w2"},
            "loser": {"_id": "l2", "uid": "l2"},
            "provider": "mal",
            "tracker_id": "99",
            "created_at": _naive_utc_now() - timedelta(seconds=600),
        })

        with (
            patch.object(tracker_transfers, "renew_write_lease", side_effect=[True, False]) as renew_spy,
            self.assertLogs("anisync.auth", level="WARNING") as logs,
        ):
            finished = tracker_transfers.resume_stale_transfers(older_than_seconds=300)

        self.assertEqual(finished, 1)
        self.assertEqual(renew_spy.call_count, 2)
        self.assertIsNone(self.transfers.find_one({"_id": job1["_id"]}))
        self.assertIsNotNone(self.transfers.find_one({"_id": "second-job"}))
        self.assertIn("lost its lease", "\n".join(logs.output))
