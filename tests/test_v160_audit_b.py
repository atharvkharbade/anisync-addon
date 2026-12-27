import tests  # noqa: F401  isort: skip

import asyncio
import threading
import time
import unittest
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import mongomock

from app.api import anilist as anilist_api
from app.api import kitsu as kitsu_api
from app.api import mal as mal_api
from app.factory import create_app
from app.routes import meta as meta_route
from app.routes.auth import helpers as auth_helpers
from app.routes.auth import tracker_transfers
from app.routes.meta import headers as meta_headers
from app.services import db as root_db
from app.services.db import kitsu_grants, playback_grants, write_leases
from app.services.db import users as db_users
from app.services.db import watchlist as db_watchlist


def _naive_utc_now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


class TestB1StaleTrackerTransfers(unittest.IsolatedAsyncioTestCase):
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


def _make_b2_kitsu_anime(status: str = "finished", ep_count: int = 6) -> dict:
    return {
        "data": {
            "id": "10",
            "attributes": {
                "canonicalTitle": "B2 Test Anime",
                "titles": {"en": "B2 Test Anime"},
                "synopsis": "Show synopsis.",
                "status": status,
                "subtype": "TV",
                "episodeCount": ep_count,
                "posterImage": {"large": "https://media.kitsu.app/poster.jpg"},
            },
        }
    }


def _make_b2_anizp(ep_count: int = 6) -> dict:
    episodes = {}
    for idx in range(1, ep_count + 1):
        episodes[str(idx)] = {
            "episodeNumber": idx,
            "title": {"en": f"Episode {idx} Title"},
            "summary": f"Spoiler summary for episode {idx}",
            "overview": f"Spoiler summary for episode {idx}",
            "image": f"https://media.kitsu.app/ep_{idx}.jpg",
            "airDateUtc": "2020-01-01T00:00:00Z",
        }
    return {
        "mappings": {"kitsu_id": 10, "mal_id": 100, "anilist_id": 200},
        "episodes": episodes,
    }


class TestB2MetaStatusProgressConsistency(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.app = create_app()
        self.db = mongomock.MongoClient()["anisync_b2"]
        self.users = self.db.get_collection("users")
        self.uid = "user_b2_test"
        meta_headers._meta_fallback_rate_limits.clear()

        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        for mod in (root_db, db_users, db_watchlist, kitsu_grants):
            if hasattr(mod, "db"):
                self.stack.enter_context(patch.object(mod, "db", self.db))
        for mod in (db_users, kitsu_grants):
            if hasattr(mod, "users_collection"):
                self.stack.enter_context(patch.object(mod, "users_collection", self.users))

    def _seed_user(self, **extra) -> dict:
        user = {
            "_id": self.uid,
            "uid": self.uid,
            "show_watched_tags": True,
            "show_tracking_in_synopsis": True,
            "spoiler_protection": "all",
            "show_filler_tags": False,
            "show_airing_in_synopsis": False,
            "show_page_links": False,
            **extra,
        }
        self.users.replace_one({"_id": self.uid}, user, upsert=True)
        return user

    async def _run_meta(self, user: dict, *, extra_patches=None):
        kitsu_data = _make_b2_kitsu_anime(ep_count=6)
        anizp_data = _make_b2_anizp(ep_count=6)
        access = SimpleNamespace(user=user, legacy=False, notice_only=False, has_notice=False)

        with ExitStack() as stack:
            stack.enter_context(patch.object(meta_route, "resolve_install", return_value=access))
            stack.enter_context(patch.object(meta_route, "resolve", AsyncMock(return_value=("100", "200"))))
            stack.enter_context(
                patch.object(meta_route, "resolve_external_ids", Mock(return_value=(None, None, None, False)))
            )
            stack.enter_context(patch.object(meta_route, "fetch_kitsu_meta", AsyncMock(return_value=kitsu_data)))
            stack.enter_context(patch.object(meta_route, "fetch_anizp_metadata", AsyncMock(return_value=anizp_data)))
            stack.enter_context(patch.object(meta_route, "fetch_cinemeta_metadata", AsyncMock(return_value={})))
            stack.enter_context(
                patch.object(meta_route, "fetch_provider_overrides", AsyncMock(return_value=(None, None)))
            )
            stack.enter_context(patch.object(meta_route, "get_afl_episode_types", return_value={}))
            stack.enter_context(patch.object(meta_route, "get_episode_schedule", return_value=[]))
            stack.enter_context(patch.object(meta_route, "get_show_details", AsyncMock(return_value={})))
            stack.enter_context(patch.object(meta_route, "get_mal_cast", AsyncMock(return_value=[])))
            stack.enter_context(patch.object(meta_route, "get_kitsu_cast", AsyncMock(return_value=[])))
            for p in extra_patches or []:
                stack.enter_context(p)
            async with self.app.test_request_context(f"/{self.uid}/meta/series/kitsu%3A10.json"):
                resp = await meta_route.handle_meta(self.uid, "series", "kitsu:10")
        return resp, (await resp.get_json())["meta"]

    def _assert_progress_consistency(self, meta: dict, expected_n: int, *, expect_header: bool, total_eps: int = 6):
        videos = meta["videos"]
        self.assertEqual(len(videos), total_eps)
        for v in videos:
            ep = v["episode"]
            if ep <= expected_n:
                self.assertTrue(v["title"].startswith("[Watched] "), f"Ep {ep} missing [Watched]: {v['title']}")
                self.assertEqual(v["overview"], f"Spoiler summary for episode {ep}")
                self.assertEqual(v["thumbnail"], f"https://media.kitsu.app/ep_{ep}.jpg")
            else:
                self.assertFalse(v["title"].startswith("[Watched] "), f"Ep {ep} unexpectedly watched: {v['title']}")
                self.assertEqual(v["overview"], "")
                self.assertIn("/blur/thumb.jpg?", v["thumbnail"])

        desc = meta.get("description") or ""
        if expect_header:
            self.assertIn(f"[Status: Watching • Progress: {expected_n}/{total_eps} Ep]", desc)
        else:
            self.assertNotIn("[Status:", desc)

    async def test_case_a_progress_from_db_cache(self):
        user = self._seed_user(mal_enabled=True, mal_access_token="tok-mal")
        db_watchlist.save_user_anime_meta_status(
            self.uid,
            status="watching",
            progress=3,
            total_episodes=6,
            score=0,
            mal_id="100",
            anilist_id="200",
            tracker="mal",
        )
        mal_mock = AsyncMock(side_effect=AssertionError("live MAL lookup should not run when cached"))
        _, meta = await self._run_meta(
            user,
            extra_patches=[patch.object(mal_api, "get_anime_details", mal_mock)],
        )
        self._assert_progress_consistency(meta, 3, expect_header=True)
        mal_mock.assert_not_awaited()

    async def test_case_b_progress_only_from_live_header_lookup(self):
        user = self._seed_user(mal_enabled=True, mal_access_token="tok-mal")
        mal_details = {
            "num_episodes": 6,
            "my_list_status": {"status": "watching", "num_episodes_watched": 4, "score": 0},
        }
        _, meta = await self._run_meta(
            user,
            extra_patches=[
                patch.object(root_db, "get_or_refresh_mal_token", AsyncMock(return_value="tok-mal")),
                patch.object(root_db, "reset_mal_error_counter", Mock()),
                patch.object(mal_api, "get_anime_details", AsyncMock(return_value=mal_details)),
            ],
        )
        self._assert_progress_consistency(meta, 4, expect_header=True)

    async def test_case_c_progress_only_from_lookup_kitsu_status(self):
        user = self._seed_user(kitsu_link_id="kl-b2", kitsu_user_id="555", kitsu_enabled=True)
        self.db.get_collection("kitsu_user_grants").insert_one({
            "_id": self.uid,
            "link_id": "kl-b2",
            "token_expired": False,
        })
        kitsu_entry = {
            "status": "current",
            "progress": 2,
            "anime": {"episodeCount": 6},
        }
        _, meta = await self._run_meta(
            user,
            extra_patches=[
                patch("app.services.kitsu_user_auth.call_with_kitsu_token", AsyncMock(return_value=kitsu_entry)),
            ],
        )
        self._assert_progress_consistency(meta, 2, expect_header=True)

    async def test_case_d_live_lookups_timeout_means_no_progress(self):
        user = self._seed_user(
            mal_enabled=True,
            mal_access_token="tok-mal",
            anilist_enabled=True,
            anilist_token="tok-al",
            anilist_id="999",
        )
        _, meta = await self._run_meta(
            user,
            extra_patches=[
                patch.object(root_db, "get_or_refresh_mal_token", AsyncMock(return_value="tok-mal")),
                patch.object(root_db, "is_anilist_in_cooldown", Mock(return_value=False)),
                patch.object(mal_api, "get_anime_details", AsyncMock(side_effect=TimeoutError())),
                patch.object(anilist_api, "_gql", AsyncMock(side_effect=TimeoutError())),
            ],
        )
        self._assert_progress_consistency(meta, 0, expect_header=False)

    async def test_slow_header_lookup_does_not_starve_enrichment_sources(self):
        user = self._seed_user(
            show_watched_tags=False,
            spoiler_protection="off",
            show_tracking_in_synopsis=True,
            metadata_provider="custom",
            meta_backdrop_provider="fanarttv",
            meta_episodes_provider="tvdb",
        )
        completed = set()

        async def slow_header(*args, **kwargs):
            await asyncio.sleep(2.0)
            return "[Status: Watching • Progress: 2/6 Ep]", None, False

        async def fake_fanart(*args, **kwargs):
            await asyncio.sleep(0.15)
            completed.add("fanart")
            return {"showbackground": [{"url": "https://fanart.example/bg.jpg", "likes": "10"}]}

        async def fake_tvdb_episodes(*args, **kwargs):
            await asyncio.sleep(0.15)
            completed.add("tvdb")
            return [{"seasonNumber": 1, "number": 1, "name": "TVDB Ep 1"}]

        async def fake_show_details(*args, **kwargs):
            await asyncio.sleep(0.15)
            completed.add("anilist_details")
            return {"genres": ["Action"], "studios": ["Studio B2"]}

        orig_map = meta_route.map_kitsu_to_stremio
        captured_kwargs = {}

        def spy_map(*args, **kwargs):
            captured_kwargs.update(kwargs)
            return orig_map(*args, **kwargs)

        start = time.monotonic()
        resp, meta = await self._run_meta(
            user,
            extra_patches=[
                patch.object(
                    meta_route, "resolve_external_ids", Mock(return_value=("tt1234567", "99999", None, False))
                ),
                patch.object(meta_route, "resolve_user_status", side_effect=slow_header),
                patch("app.services.fanart.fetch_fanart", side_effect=fake_fanart),
                patch("app.services.tvdb.fetch_tvdb_episodes", side_effect=fake_tvdb_episodes),
                patch.object(meta_route, "get_show_details", side_effect=fake_show_details),
                patch.object(meta_route, "map_kitsu_to_stremio", side_effect=spy_map),
            ],
        )
        elapsed = time.monotonic() - start

        self.assertEqual(completed, {"fanart", "tvdb", "anilist_details"})
        self.assertEqual(captured_kwargs["fanart_data"]["showbackground"][0]["url"], "https://fanart.example/bg.jpg")
        self.assertEqual(captured_kwargs["tvdb_episodes"][0]["name"], "TVDB Ep 1")
        self.assertEqual(captured_kwargs["show_details"]["studios"], ["Studio B2"])
        self.assertNotIn("[Status:", meta.get("description") or "")
        self.assertLess(elapsed, 2.0)
        self.assertEqual(resp.headers["Cache-Control"], "public, max-age=300, stale-while-revalidate=600")
        for t in list(meta_route._keep_alive):
            t.cancel()
        if meta_route._keep_alive:
            await asyncio.gather(*list(meta_route._keep_alive), return_exceptions=True)

    async def test_status_timeout_sets_degraded_short_cache(self):
        user = self._seed_user(
            show_watched_tags=False,
            spoiler_protection="off",
            show_tracking_in_synopsis=True,
        )
        resp, meta = await self._run_meta(
            user,
            extra_patches=[
                patch.object(meta_route, "resolve_user_status", AsyncMock(side_effect=TimeoutError())),
            ],
        )
        self.assertNotIn("[Status:", meta.get("description") or "")
        self.assertEqual(resp.headers["Cache-Control"], "public, max-age=300, stale-while-revalidate=600")

    async def test_parallel_header_lookups_prefer_mal_over_anilist_over_kitsu_and_save_only_winner(self):
        user = self._seed_user(
            show_watched_tags=True,
            spoiler_protection="all",
            show_tracking_in_synopsis=True,
            mal_enabled=True,
            mal_access_token="tok-mal",
            anilist_enabled=True,
            anilist_token="tok-al",
            anilist_id="999",
            kitsu_link_id="kl-b2",
            kitsu_user_id="555",
            kitsu_enabled=True,
        )
        self.db.get_collection("kitsu_user_grants").insert_one({
            "_id": self.uid,
            "link_id": "kl-b2",
            "token_expired": False,
        })

        async def slow_mal(*args, **kwargs):
            await asyncio.sleep(0.08)
            return {
                "num_episodes": 12,
                "my_list_status": {"status": "watching", "num_episodes_watched": 5, "score": 8},
            }

        async def fast_anilist(*args, **kwargs):
            await asyncio.sleep(0.01)
            return {
                "data": {
                    "MediaList": {
                        "status": "CURRENT",
                        "progress": 3,
                        "score": 7,
                        "media": {"episodes": 24},
                    }
                }
            }

        async def fast_kitsu(*args, **kwargs):
            await asyncio.sleep(0.01)
            return {"status": "current", "progress": 1, "anime": {"episodeCount": 6}}

        with (
            patch.object(root_db, "get_or_refresh_mal_token", AsyncMock(return_value="tok-mal")),
            patch.object(root_db, "reset_mal_error_counter", Mock()),
            patch.object(root_db, "is_anilist_in_cooldown", Mock(return_value=False)),
            patch.object(root_db, "reset_anilist_error_counter", Mock()),
            patch.object(mal_api, "get_anime_details", side_effect=slow_mal),
            patch.object(anilist_api, "_gql", side_effect=fast_anilist),
            patch("app.services.kitsu_user_auth.call_with_kitsu_token", side_effect=fast_kitsu),
            patch.object(
                root_db, "save_user_anime_meta_status", wraps=db_watchlist.save_user_anime_meta_status
            ) as save_meta_spy,
            patch.object(
                db_watchlist, "save_kitsu_anime_status", wraps=db_watchlist.save_kitsu_anime_status
            ) as save_kitsu_spy,
        ):
            hdr = await meta_headers.build_user_status_header(
                user, self.uid, mal_id="100", anilist_id="200", kitsu_id="10"
            )

        self.assertEqual(hdr, "[Status: Watching • Progress: 5/12 Ep • Your Rating: 8/10]")
        self.assertEqual(save_meta_spy.call_count, 1)
        self.assertEqual(save_meta_spy.call_args.kwargs["tracker"], "mal")
        save_kitsu_spy.assert_not_called()
        docs = list(self.db.get_collection("user_anime_status_cache").find({"uid": self.uid}))
        self.assertEqual(len(docs), 1)
        self.assertEqual(docs[0]["tracker"], "mal")
        self.assertEqual(docs[0]["progress"], 5)
        self.assertEqual(docs[0]["total_episodes"], 12)

    async def test_shielded_status_timeout_warms_cache_for_next_request(self):
        user = self._seed_user(
            show_watched_tags=False,
            spoiler_protection="off",
            show_tracking_in_synopsis=True,
            mal_enabled=True,
            mal_access_token="tok-mal",
        )
        release = asyncio.Event()
        mal_calls = 0

        async def slow_mal(*args, **kwargs):
            nonlocal mal_calls
            mal_calls += 1
            await release.wait()
            return {
                "num_episodes": 6,
                "my_list_status": {"status": "watching", "num_episodes_watched": 3, "score": 0},
            }

        with (
            patch.object(root_db, "get_or_refresh_mal_token", AsyncMock(return_value="tok-mal")),
            patch.object(root_db, "reset_mal_error_counter", Mock()),
            patch.object(mal_api, "get_anime_details", side_effect=slow_mal),
        ):
            resp1, meta1 = await self._run_meta(user)
            self.assertNotIn("[Status:", meta1.get("description") or "")
            self.assertEqual(resp1.headers["Cache-Control"], "public, max-age=300, stale-while-revalidate=600")
            self.assertTrue(meta_route._keep_alive)

            # Let the shielded background status task complete and populate the cache.
            release.set()
            await asyncio.gather(*list(meta_route._keep_alive), return_exceptions=True)

            # Request 2 is served warm from cache without another live MAL call.
            resp2, meta2 = await self._run_meta(user)
            self.assertIn("[Status: Watching • Progress: 3/6 Ep]", meta2.get("description") or "")
            self.assertEqual(mal_calls, 1)
            self.assertEqual(resp2.headers["Cache-Control"], "public, max-age=60, stale-while-revalidate=120")

    async def test_fast_mal_hit_skips_slow_anilist_and_kitsu(self):
        user = self._seed_user(
            mal_enabled=True,
            mal_access_token="tok-mal",
            anilist_enabled=True,
            anilist_token="tok-al",
            anilist_id="999",
            kitsu_link_id="kl-b2",
            kitsu_user_id="555",
            kitsu_enabled=True,
        )
        self.db.get_collection("kitsu_user_grants").insert_one({
            "_id": self.uid,
            "link_id": "kl-b2",
            "token_expired": False,
        })

        async def fast_mal(*args, **kwargs):
            await asyncio.sleep(0.02)
            return {
                "num_episodes": 12,
                "my_list_status": {"status": "watching", "num_episodes_watched": 5, "score": 0},
            }

        async def hanging(*args, **kwargs):
            await asyncio.sleep(2.0)
            return {}

        al_mock = AsyncMock(side_effect=hanging)
        kitsu_mock = AsyncMock(side_effect=hanging)
        with (
            patch.object(root_db, "get_or_refresh_mal_token", AsyncMock(return_value="tok-mal")),
            patch.object(root_db, "reset_mal_error_counter", Mock()),
            patch.object(root_db, "is_anilist_in_cooldown", Mock(return_value=False)),
            patch.object(mal_api, "get_anime_details", side_effect=fast_mal),
            patch.object(anilist_api, "_gql", al_mock),
            patch("app.services.kitsu_user_auth.call_with_kitsu_token", kitsu_mock),
        ):
            start = time.monotonic()
            hdr, chosen, failed = await meta_headers.resolve_user_status(
                user, self.uid, mal_id="100", anilist_id="200", kitsu_id="10"
            )
            elapsed = time.monotonic() - start

        self.assertEqual(hdr, "[Status: Watching • Progress: 5/12 Ep]")
        self.assertEqual(chosen["tracker"], "mal")
        self.assertFalse(failed)
        self.assertLess(elapsed, 0.4)
        al_mock.assert_not_called()
        kitsu_mock.assert_not_called()

    async def test_mal_miss_anilist_hit_beats_faster_kitsu_hit(self):
        user = self._seed_user(
            mal_enabled=True,
            mal_access_token="tok-mal",
            anilist_enabled=True,
            anilist_token="tok-al",
            anilist_id="999",
            kitsu_link_id="kl-b2",
            kitsu_user_id="555",
            kitsu_enabled=True,
        )
        self.db.get_collection("kitsu_user_grants").insert_one({
            "_id": self.uid,
            "link_id": "kl-b2",
            "token_expired": False,
        })

        async def mal_miss(*args, **kwargs):
            await asyncio.sleep(0.02)
            return {"num_episodes": 12}

        async def slower_anilist(*args, **kwargs):
            await asyncio.sleep(0.08)
            return {
                "data": {
                    "MediaList": {
                        "status": "CURRENT",
                        "progress": 4,
                        "score": 0,
                        "media": {"episodes": 12},
                    }
                }
            }

        async def faster_kitsu(*args, **kwargs):
            await asyncio.sleep(0.01)
            return {"status": "current", "progress": 1, "anime": {"episodeCount": 6}}

        with (
            patch.object(root_db, "get_or_refresh_mal_token", AsyncMock(return_value="tok-mal")),
            patch.object(root_db, "reset_mal_error_counter", Mock()),
            patch.object(root_db, "is_anilist_in_cooldown", Mock(return_value=False)),
            patch.object(root_db, "reset_anilist_error_counter", Mock()),
            patch.object(mal_api, "get_anime_details", side_effect=mal_miss),
            patch.object(anilist_api, "_gql", side_effect=slower_anilist),
            patch("app.services.kitsu_user_auth.call_with_kitsu_token", side_effect=faster_kitsu),
            patch.object(
                db_watchlist, "save_kitsu_anime_status", wraps=db_watchlist.save_kitsu_anime_status
            ) as save_kitsu_spy,
        ):
            hdr, chosen, failed = await meta_headers.resolve_user_status(
                user, self.uid, mal_id="100", anilist_id="200", kitsu_id="10"
            )

        self.assertEqual(hdr, "[Status: Watching • Progress: 4/12 Ep]")
        self.assertEqual(chosen["tracker"], "anilist")
        self.assertEqual(chosen["progress"], 4)
        self.assertEqual(chosen["total_episodes"], 12)
        self.assertFalse(failed)
        save_kitsu_spy.assert_not_called()
        docs = list(self.db.get_collection("user_anime_status_cache").find({"uid": self.uid}))
        self.assertEqual(len(docs), 1)
        self.assertEqual(docs[0]["tracker"], "anilist")

    async def test_handle_meta_mal_and_kitsu_linked_mal_wins_and_single_rate_limit(self):
        user = self._seed_user(
            show_watched_tags=True,
            show_tracking_in_synopsis=True,
            spoiler_protection="all",
            mal_enabled=True,
            mal_access_token="tok-mal",
            kitsu_link_id="kl-b2",
            kitsu_user_id="555",
            kitsu_enabled=True,
        )
        self.db.get_collection("kitsu_user_grants").insert_one({
            "_id": self.uid,
            "link_id": "kl-b2",
            "token_expired": False,
        })
        mal_details = {
            "num_episodes": 6,
            "my_list_status": {"status": "watching", "num_episodes_watched": 5, "score": 0},
        }
        kitsu_mock = AsyncMock(return_value={"status": "current", "progress": 1, "anime": {"episodeCount": 6}})
        _, meta = await self._run_meta(
            user,
            extra_patches=[
                patch.object(root_db, "get_or_refresh_mal_token", AsyncMock(return_value="tok-mal")),
                patch.object(root_db, "reset_mal_error_counter", Mock()),
                patch.object(mal_api, "get_anime_details", AsyncMock(return_value=mal_details)),
                patch("app.services.kitsu_user_auth.call_with_kitsu_token", kitsu_mock),
            ],
        )
        self._assert_progress_consistency(meta, 5, expect_header=True)
        kitsu_mock.assert_not_called()
        self.assertEqual(len(meta_headers._meta_fallback_rate_limits[self.uid]), 1)

    async def test_all_trackers_internal_error_uses_short_degraded_cache(self):
        user = self._seed_user(
            show_watched_tags=False,
            spoiler_protection="off",
            show_tracking_in_synopsis=True,
            mal_enabled=True,
            mal_access_token="tok-mal",
            anilist_enabled=True,
            anilist_token="tok-al",
            anilist_id="999",
        )
        resp, meta = await self._run_meta(
            user,
            extra_patches=[
                patch.object(root_db, "get_or_refresh_mal_token", AsyncMock(return_value="tok-mal")),
                patch.object(root_db, "is_anilist_in_cooldown", Mock(return_value=False)),
                patch.object(mal_api, "get_anime_details", AsyncMock(side_effect=RuntimeError("mal 500"))),
                patch.object(anilist_api, "_gql", AsyncMock(side_effect=RuntimeError("anilist 500"))),
            ],
        )
        self.assertNotIn("[Status:", meta.get("description") or "")
        self.assertEqual(resp.headers["Cache-Control"], "public, max-age=300, stale-while-revalidate=600")

    async def test_need_progress_and_show_tracking_combinations(self):
        # 1. need_progress=False + show_tracking=True -> watched_progress stays 0, canonical_total_episodes set
        user_track_only = self._seed_user(
            show_watched_tags=False,
            show_filler_tags=False,
            spoiler_protection="off",
            show_tracking_in_synopsis=True,
            mal_enabled=True,
            mal_access_token="tok-mal",
        )
        orig_map = meta_route.map_kitsu_to_stremio
        captured_a = {}

        def spy_map_a(*args, **kwargs):
            captured_a.update(kwargs)
            return orig_map(*args, **kwargs)

        mal_details = {
            "num_episodes": 12,
            "my_list_status": {"status": "watching", "num_episodes_watched": 4, "score": 0},
        }
        _, meta_a = await self._run_meta(
            user_track_only,
            extra_patches=[
                patch.object(root_db, "get_or_refresh_mal_token", AsyncMock(return_value="tok-mal")),
                patch.object(root_db, "reset_mal_error_counter", Mock()),
                patch.object(mal_api, "get_anime_details", AsyncMock(return_value=mal_details)),
                patch.object(meta_route, "map_kitsu_to_stremio", side_effect=spy_map_a),
            ],
        )
        self.assertEqual(captured_a["watched_progress"], 0)
        self.assertEqual(captured_a["canonical_total_episodes"], 12)
        self.assertIn("[Status: Watching • Progress: 4/12 Ep]", meta_a.get("description") or "")

        # 2. need_progress=True + show_tracking=False -> uses standalone lookup_kitsu_status, normalizes 0 -> None
        self.db.get_collection("user_anime_status_cache").delete_many({"uid": self.uid})
        meta_headers._meta_fallback_rate_limits.clear()
        user_kitsu_only = self._seed_user(
            show_watched_tags=True,
            show_filler_tags=False,
            spoiler_protection="off",
            show_tracking_in_synopsis=False,
            kitsu_link_id="kl-b2",
            kitsu_user_id="555",
            kitsu_enabled=True,
        )
        self.db.get_collection("kitsu_user_grants").insert_one({
            "_id": self.uid,
            "link_id": "kl-b2",
            "token_expired": False,
        })
        captured_b = {}

        def spy_map_b(*args, **kwargs):
            captured_b.update(kwargs)
            return orig_map(*args, **kwargs)

        kitsu_entry = {"status": "current", "progress": 2, "anime": {"episodeCount": 0}}
        with patch.object(meta_route, "lookup_kitsu_status", wraps=meta_headers.lookup_kitsu_status) as lookup_spy:
            _, meta_b = await self._run_meta(
                user_kitsu_only,
                extra_patches=[
                    patch("app.services.kitsu_user_auth.call_with_kitsu_token", AsyncMock(return_value=kitsu_entry)),
                    patch.object(meta_route, "map_kitsu_to_stremio", side_effect=spy_map_b),
                ],
            )
        lookup_spy.assert_awaited_once()
        self.assertEqual(captured_b["watched_progress"], 2)
        self.assertIsNone(captured_b["canonical_total_episodes"])
        self.assertNotIn("[Status:", meta_b.get("description") or "")

    def _seed_kitsu_only_user(self):
        self.db.get_collection("user_anime_status_cache").delete_many({"uid": self.uid})
        meta_headers._meta_fallback_rate_limits.clear()
        user = self._seed_user(
            show_watched_tags=True,
            show_filler_tags=False,
            spoiler_protection="off",
            show_tracking_in_synopsis=False,
            kitsu_link_id="kl-b2",
            kitsu_user_id="555",
            kitsu_enabled=True,
        )
        self.db.get_collection("kitsu_user_grants").replace_one(
            {"_id": self.uid}, {"_id": self.uid, "link_id": "kl-b2", "token_expired": False}, upsert=True,
        )
        return user

    async def test_kitsu_only_lookup_error_uses_short_degraded_cache(self):
        user = self._seed_kitsu_only_user()
        resp, meta = await self._run_meta(
            user,
            extra_patches=[
                patch(
                    "app.services.kitsu_user_auth.call_with_kitsu_token",
                    AsyncMock(side_effect=RuntimeError("kitsu 500")),
                ),
            ],
        )
        self.assertFalse(any("[Watched]" in (v.get("title") or "") for v in meta["videos"]))
        self.assertEqual(resp.headers["Cache-Control"], "public, max-age=300, stale-while-revalidate=600")

    async def test_rate_limited_kitsu_lookup_uses_short_degraded_cache(self):
        user = self._seed_kitsu_only_user()
        now = time.time()
        meta_headers._meta_fallback_rate_limits[str(user["uid"])] = [now] * meta_headers._FALLBACK_RATE_LIMIT
        kitsu_call = AsyncMock(return_value={"status": "current", "progress": 3, "anime": {"episodeCount": 6}})
        resp, _ = await self._run_meta(
            user, extra_patches=[patch("app.services.kitsu_user_auth.call_with_kitsu_token", kitsu_call)],
        )
        kitsu_call.assert_not_awaited()
        self.assertEqual(resp.headers["Cache-Control"], "public, max-age=300, stale-while-revalidate=600")

    async def test_rate_limited_header_lookup_reports_failure(self):
        user = self._seed_user(show_tracking_in_synopsis=True, mal_enabled=True, mal_access_token="tok-mal")
        meta_headers._meta_fallback_rate_limits[str(user["uid"])] = [time.time()] * meta_headers._FALLBACK_RATE_LIMIT
        self.db.get_collection("user_anime_status_cache").delete_many({"uid": self.uid})
        header, chosen, failed = await meta_headers.resolve_user_status(user, self.uid, mal_id="100")
        self.assertIsNone(header)
        self.assertIsNone(chosen)
        self.assertTrue(failed)

    async def test_kitsu_only_progress_is_capped_at_episode_total(self):
        user = self._seed_kitsu_only_user()
        captured = {}
        orig_map = meta_route.map_kitsu_to_stremio

        def spy_map(*args, **kwargs):
            captured.update(kwargs)
            return orig_map(*args, **kwargs)

        kitsu_entry = {"status": "current", "progress": 9, "anime": {"episodeCount": 6}}
        await self._run_meta(
            user,
            extra_patches=[
                patch("app.services.kitsu_user_auth.call_with_kitsu_token", AsyncMock(return_value=kitsu_entry)),
                patch.object(meta_route, "map_kitsu_to_stremio", side_effect=spy_map),
            ],
        )
        self.assertEqual(captured["watched_progress"], 6)
        self.assertEqual(captured["canonical_total_episodes"], 6)


class TestB3KitsuSearchGenres(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.app = create_app()
        self.db = mongomock.MongoClient()["anisync_b3"]

    @staticmethod
    def _kitsu_payload() -> dict:
        def _item(kid: str, title: str, cat_ids: list[str] | None) -> dict:
            entry = {
                "id": kid,
                "attributes": {
                    "canonicalTitle": title,
                    "titles": {"en": title},
                    "subtype": "TV",
                    "status": "finished",
                    "startDate": "2023-09-29",
                    "averageRating": "85.0",
                    "episodeCount": 12,
                },
            }
            if cat_ids is not None:
                entry["relationships"] = {
                    "categories": {"data": [{"type": "categories", "id": cid} for cid in cat_ids]}
                }
            return entry

        return {
            "data": [
                _item("1", "Cyber Ninja", ["10", "11", "12", "13", "14"]),
                _item("2", "Starlight Witch", ["15", "16", "17"]),
                _item("3", "Cozy Cafe", ["18", "19"]),
                _item("4", "Tag Only Show", ["13", "17"]),
                _item("5", "No Categories Show", None),
            ],
            "included": [
                {"id": "10", "type": "categories", "attributes": {"title": "Action"}},
                {"id": "11", "type": "categories", "attributes": {"title": "Science Fiction"}},
                {"id": "12", "type": "categories", "attributes": {"title": "Sci-Fi"}},
                {"id": "13", "type": "categories", "attributes": {"title": "Shounen"}},
                {"id": "14", "type": "categories", "attributes": {"title": "Demon"}},
                {"id": "15", "type": "categories", "attributes": {"title": "Magical Girl"}},
                {"id": "16", "type": "categories", "attributes": {"title": "Drama"}},
                {"id": "17", "type": "categories", "attributes": {"title": "Elf"}},
                {"id": "18", "type": "categories", "attributes": {"title": "Comedy"}},
                {"id": "19", "type": "categories", "attributes": {"title": "Slice of Life"}},
                {"id": "99", "type": "mappings", "attributes": {"title": "Horror"}},
            ],
        }

    async def test_kitsu_included_categories_mapped_to_anilist_genres(self):
        from app.routes.catalog.search import handle_search_catalog

        client = Mock(get=AsyncMock(return_value=Mock(status_code=200, json=Mock(return_value=self._kitsu_payload()))))
        with (
            patch("app.services.db.db", self.db),
            patch("app.routes.catalog.search.kitsu_login_enabled", return_value=False),
            patch("app.routes.catalog.search.get_client", return_value=client),
            patch("app.routes.catalog.search.format_catalog_metas_async", side_effect=lambda metas, *_: metas),
        ):
            async with self.app.test_request_context("/"):
                resp = await handle_search_catalog({}, "u", "series", "anisync_search", {"search": "frieren"})

        params = client.get.call_args.kwargs["params"]
        self.assertEqual(params.get("include"), "categories")
        self.assertEqual(params.get("fields[categories]"), "title")

        metas = (await resp.get_json())["metas"]
        by_id = {m["id"]: m["genres"] for m in metas}
        self.assertEqual(
            by_id,
            {
                "kitsu:1": ["Action", "Sci-Fi"],
                "kitsu:2": ["Mahou Shoujo", "Drama"],
                "kitsu:3": ["Comedy", "Slice of Life"],
                "kitsu:4": [],
                "kitsu:5": [],
            },
        )
        cached = self.db.get_collection("kitsu_search_cache").find_one({"query": "frieren", "offset": 0, "nsfw": False})
        self.assertIsNotNone(cached)
        self.assertEqual({m["id"]: m["genres"] for m in cached["metas"]}, by_id)

    async def test_hidden_genre_filters_out_kitsu_search_results(self):
        from app.routes.catalog.search import handle_search_catalog

        client = Mock(get=AsyncMock(return_value=Mock(status_code=200, json=Mock(return_value=self._kitsu_payload()))))
        with (
            patch("app.services.db.db", self.db),
            patch("app.routes.catalog.search.kitsu_login_enabled", return_value=False),
            patch("app.routes.catalog.search.get_client", return_value=client),
            patch("app.routes.catalog.search.format_catalog_metas_async", side_effect=lambda metas, *_: metas),
        ):
            async with self.app.test_request_context("/"):
                resp1 = await handle_search_catalog(
                    {"excluded_genres": ["Sci-Fi", "Mahou Shoujo"]},
                    "u1",
                    "series",
                    "anisync_search",
                    {"search": "frieren"},
                )
                resp2 = await handle_search_catalog(
                    {"excluded_genres": ["Comedy"]},
                    "u2",
                    "series",
                    "anisync_search",
                    {"search": "frieren"},
                )

        self.assertEqual([m["id"] for m in (await resp1.get_json())["metas"]], ["kitsu:3", "kitsu:4", "kitsu:5"])
        self.assertEqual(
            [m["id"] for m in (await resp2.get_json())["metas"]],
            ["kitsu:1", "kitsu:2", "kitsu:4", "kitsu:5"],
        )
        self.assertEqual(client.get.await_count, 1)

    async def test_legacy_cache_entry_without_genres_is_rejected_and_refetched(self):
        from app.routes.catalog.search import handle_search_catalog

        cache_col = self.db.get_collection("kitsu_search_cache")
        cache_col.insert_one(
            {
                "query": "frieren",
                "offset": 0,
                "nsfw": False,
                "expires_at": _naive_utc_now() + timedelta(hours=12),
                "metas": [
                    {
                        "id": "kitsu:999",
                        "type": "series",
                        "name": "Stale Cached Show",
                        "score": 8.0,
                        "year": 2023,
                        "date_val": 20230929,
                    }
                ],
            }
        )

        client = Mock(get=AsyncMock(return_value=Mock(status_code=200, json=Mock(return_value=self._kitsu_payload()))))
        with (
            patch("app.services.db.db", self.db),
            patch("app.routes.catalog.search.kitsu_login_enabled", return_value=False),
            patch("app.routes.catalog.search.get_client", return_value=client),
            patch("app.routes.catalog.search.format_catalog_metas_async", side_effect=lambda metas, *_: metas),
        ):
            async with self.app.test_request_context("/"):
                resp = await handle_search_catalog(
                    {"excluded_genres": ["Sci-Fi"]},
                    "u",
                    "series",
                    "anisync_search",
                    {"search": "frieren"},
                )

        self.assertEqual(client.get.await_count, 1)
        ids = [m["id"] for m in (await resp.get_json())["metas"]]
        self.assertNotIn("kitsu:999", ids)
        self.assertEqual(ids, ["kitsu:2", "kitsu:3", "kitsu:4", "kitsu:5"])

        refreshed = cache_col.find_one({"query": "frieren", "offset": 0, "nsfw": False})
        self.assertIsNotNone(refreshed)
        self.assertTrue(all(isinstance(m.get("genres"), list) for m in refreshed["metas"]))
        self.assertEqual(refreshed["metas"][0]["id"], "kitsu:1")
        self.assertEqual(refreshed["metas"][0]["genres"], ["Action", "Sci-Fi"])


if __name__ == "__main__":
    unittest.main()
