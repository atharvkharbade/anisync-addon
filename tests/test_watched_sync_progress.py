import tests  # noqa: F401  isort: skip

import unittest
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock, patch

from quart import render_template

from app.factory import create_app
from app.routes.auth import watched_sync as routes
from app.services import watched_push
from app.services.watched_titles import PushResult, WatchedTitle


class TestWatchedSyncProgress(unittest.IsolatedAsyncioTestCase):
    def test_get_sync_status_formats_active_stale_and_completed_runs(self):
        now = datetime.now(UTC)
        active = watched_push.get_sync_status("stremio", {
            "watched_sync_enabled": True,
            "watched_sync_progress": {
                "state": "running", "stage": "pushing",
                "processed": 12, "total": 19, "written": 8, "skipped": 1, "updated_at": now,
            },
            "watched_synced_at": now - timedelta(minutes=2),
            "watched_sync_status": "partial",
            "watched_sync_counts": {"titles": 19, "written": 0, "skipped_foreign": 1},
        })
        self.assertTrue(active["enabled"])
        self.assertEqual(active["progress"]["percent"], 63)
        self.assertEqual(active["progress"]["processed"], 12)
        self.assertEqual(active["progress"]["total"], 19)
        self.assertEqual(active["last"]["status"], "partial")
        self.assertEqual(active["last"]["counts"]["skipped_foreign"], 1)

        stale = watched_push.get_sync_status("nuvio", {
            "watched_sync_enabled": True,
            "watched_sync_progress": {
                "state": "running", "stage": "pushing",
                "processed": 4, "total": 10, "updated_at": now - timedelta(minutes=6),
            },
        })
        self.assertIsNone(stale["progress"])

    def test_preference_and_resync_initialize_and_clear_progress(self):
        with patch.object(watched_push, "grants") as grants:
            col = grants.return_value
            col.update_one.return_value.matched_count = 1
            watched_push.set_preference("stremio", {"_id": "u1", "link_id": "l1"}, True)
            enabled_set = col.update_one.call_args.args[1]["$set"]
            self.assertEqual(enabled_set["watched_sync_progress"]["state"], "queued")

            watched_push.set_preference("stremio", {
                "_id": "u1", "link_id": "l1", "watched_sync_enabled": True, "watched_consent": "c1",
            }, False)
            self.assertIn("watched_sync_progress", col.update_one.call_args.args[1]["$unset"])

            watched_push.request_full("stremio", {
                "_id": "u1", "link_id": "l1", "watched_sync_enabled": True, "watched_consent": "c1",
            })
            resync_set = col.update_one.call_args.args[1]["$set"]
            self.assertEqual(resync_set["watched_sync_progress"]["state"], "queued")

    async def test_sync_reports_progress_per_checkpoint_batch(self):
        titles = [
            WatchedTitle("10", "series", 2, 12, "Show A"),
            WatchedTitle("20", "series", 3, 12, "Show B"),
        ]
        reported = []

        async def fake_engine(grant, pending, *, before_write, checkpoint, result, **kwargs):
            checkpoint({"10": 2})
            result.written += 1
            checkpoint({"20": 3})

        grant = {"_id": "u1", "link_id": "l1", "watched_consent": "c1", "watched_sync_enabled": True}
        with (
            patch.object(watched_push, "exact_user", return_value={"uid": "u1"}),
            patch.object(watched_push, "read_state", return_value={}),
            patch.object(watched_push, "project_watched_titles", return_value=(titles, 0)),
            patch.object(watched_push, "warm_metadata", AsyncMock(return_value=False)),
            patch.object(watched_push, "checkpoint"),
            patch.dict(watched_push._ENGINES, stremio=fake_engine),
        ):
            await watched_push._sync(
                "stremio", grant, "events", PushResult(), Mock(),
                on_progress=lambda stage, proc, tot, res: reported.append((stage, proc, tot)),
            )
        self.assertEqual(reported, [("pushing", 0, 2), ("pushing", 1, 2), ("pushing", 2, 2)])

    async def test_status_endpoint_enforces_ownership_and_returns_progress(self):
        app = create_app()
        now = datetime.now(UTC)
        collection = Mock()
        collection.find_one.return_value = {
            "_id": "u1", "link_id": "l1", "watched_sync_enabled": True,
            "watched_sync_progress": {
                "state": "running", "stage": "pushing", "processed": 5, "total": 10, "updated_at": now,
            },
        }
        with (
            patch.object(routes, "target_uid", return_value="u1"),
            patch.object(routes, "exact_user", return_value={"uid": "u1"}),
            patch.object(routes, "grants", return_value=collection),
            patch.object(routes, "owns_account", side_effect=[False, True]),
        ):
            async with app.test_request_context("/watched-sync/status?provider=stremio", method="GET"):
                forbidden = await routes.watched_sync_status()
            async with app.test_request_context("/watched-sync/status?provider=bad", method="GET"):
                bad_req = await routes.watched_sync_status()
            async with app.test_request_context("/watched-sync/status?provider=stremio", method="GET"):
                ok_resp = await routes.watched_sync_status()
        self.assertEqual(forbidden[1], 403)
        self.assertEqual(bad_req[1], 400)
        self.assertEqual(ok_resp[1], 200)
        self.assertEqual(ok_resp[2]["Cache-Control"], "no-store")
        self.assertEqual(ok_resp[0]["progress"]["percent"], 50)

    async def test_watched_ui_renders_clean_copy_progress_and_stats(self):
        app = create_app()
        now = datetime.now(UTC)
        async with app.test_request_context("/configure"):
            html = await render_template(
                "playback_accounts.html",
                playback_split=True,
                playback_owner=True,
                nuvio_watched_sync_available=True,
                playback_grants={
                    "stremio": {
                        "profile_name": "Master", "login_enabled": True, "watched_sync_enabled": True,
                        "watched_synced_at": now, "watched_sync_status": "partial",
                        "watched_sync_counts": {"titles": 19, "written": 0, "skipped_foreign": 1},
                        "watched_sync_progress": {
                            "state": "running", "stage": "pushing", "processed": 12, "total": 19, "updated_at": now,
                        },
                    },
                },
            )
        self.assertIn("Mark watched in Stremio", html)
        self.assertNotIn("watched marks", html)
        self.assertIn("63% (12/19)", html)
        self.assertIn("1 item skipped (conflicting library ID).", html)

    async def test_nuvio_tracks_titles_updated_and_displays_episode_note(self):
        from app.api import nuvio
        from app.services import nuvio_user_auth, nuvio_watched_push

        titles = [
            (WatchedTitle("7", "series", 5, 12, "Show A"), 1),
            (WatchedTitle("8", "movie", 1, 1, "Movie B"), 0),
        ]
        result = PushResult()
        grant = {"account_id": "account", "profile_id": "profile", "profile_index": 2}
        profile = nuvio.Profile("profile", 2, "Profile", True, False)
        with (
            patch.object(nuvio_user_auth, "access_token", AsyncMock(return_value="access")),
            patch.object(nuvio, "profiles", AsyncMock(return_value=[profile])),
            patch.object(nuvio, "watched_cursor", AsyncMock(return_value=1)),
            patch.object(nuvio, "watched_page", AsyncMock(return_value=[])),
            patch.object(nuvio, "push_watched", AsyncMock()),
            patch.object(nuvio_watched_push, "CHUNK_SIZE", 2),
        ):
            await nuvio_watched_push.push(grant, titles, before_write=Mock(), checkpoint=Mock(), result=result)
        self.assertEqual(result.written, 5)
        self.assertEqual(result.titles_updated, 2)
        self.assertEqual(
            result.items_payload()["updated"],
            [{"id": "7", "title": "Show A", "detail": "Ep 2-5"}, {"id": "8", "title": "Movie B", "detail": "Movie"}],
        )

        now = datetime.now(UTC)
        status = watched_push.get_sync_status("nuvio", {
            "watched_sync_enabled": True,
            "watched_synced_at": now,
            "watched_sync_status": "partial",
            "watched_sync_counts": {"titles": 259, "titles_updated": 84, "written": 2000, "skipped_foreign": 0},
        })
        self.assertEqual(status["last"]["counts"]["titles_updated"], 84)

        app = create_app()
        async with app.test_request_context("/configure"):
            html = await render_template(
                "playback_accounts.html",
                playback_split=True,
                playback_owner=True,
                nuvio_watched_sync_available=True,
                playback_grants={
                    "nuvio": {
                        "profile_name": "Main", "login_enabled": True, "watched_sync_enabled": True,
                        "watched_synced_at": now, "watched_sync_status": "partial",
                        "watched_sync_counts": {"titles": 259, "titles_updated": 84, "written": 2000, "skipped_foreign": 0},
                    },
                },
            )
        self.assertIn('id="nuvio-stat-written">84<', html)
        self.assertIn("2,000 episodes marked in this pass. AniSync will resume the rest automatically.", html)
        self.assertNotIn("\u2014", html)

    async def test_cooldown_deferral_clears_stale_queued_progress(self):
        now = datetime.now(UTC)
        collection = Mock()
        collection.find_one.return_value = {
            "_id": "u1", "link_id": "l1", "watched_consent": "c1", "watched_sync_enabled": True,
            "watched_request": "req1", "watched_due_at": now,
            "watched_attempted_at": now - timedelta(seconds=5),
            "watched_sync_progress": {"state": "queued", "request": "req1", "updated_at": now},
        }
        with patch.object(watched_push, "grants", return_value=collection):
            await watched_push._run_claimed("u1", "nuvio", "lease-key", "owner-1")
        update_doc = collection.update_one.call_args.args[1]
        self.assertIn("watched_due_at", update_doc["$set"])
        self.assertIn("watched_sync_progress", update_doc["$unset"])

    async def test_watched_sync_records_checked_updated_and_skipped_names(self):
        from app.api import stremio
        from app.lib.watched_bitfield import add_watched
        from app.services import stremio_watched_push

        t_upd = WatchedTitle("11", "series", 3, 12, "Frieren")
        t_sync = WatchedTitle("12", "movie", 1, 1, "Your Name")
        t_skip = WatchedTitle("13", "series", 2, 12, "Bleach", aliases=("mal:269",))
        pending = [(t_upd, 0), (t_sync, 0), (t_skip, 0)]
        library = {
            "kitsu:11": {
                "_id": "kitsu:11", "type": "series", "_mtime": "2020-01-01T00:00:00+00:00",
                "state": {"watched": None, "video_id": None},
            },
            "kitsu:12": {
                "_id": "kitsu:12", "type": "movie", "_mtime": "2020-01-01T00:00:00+00:00",
                "state": {"timesWatched": 1, "watched": add_watched(None, ["kitsu:12"], 0, 1)},
            },
            "kitsu:13": {"_id": "kitsu:13", "type": "series", "_mtime": "2020-01-01T00:00:00+00:00", "state": {}},
            "mal:269": {"_id": "mal:269", "type": "series", "_mtime": "2020-01-01T00:00:00+00:00", "state": {}},
        }
        result = PushResult()
        with (
            patch.object(stremio, "datastore_meta_library", AsyncMock(return_value=({k: {} for k in library}, set()))),
            patch.object(stremio, "datastore_get_library", AsyncMock(side_effect=[list(library.values()), [library["kitsu:11"], library["kitsu:12"]]])),
            patch.object(stremio, "datastore_put_library", AsyncMock()),
        ):
            await stremio_watched_push.push(
                {"auth_key": "k"}, pending, before_write=Mock(), checkpoint=Mock(), result=result,
            )
        payload = result.items_payload()
        self.assertEqual([x["title"] for x in payload["updated"]], ["Frieren"])
        self.assertEqual(payload["updated"][0]["detail"], "Ep 1-3")
        self.assertEqual([x["title"] for x in payload["skipped"]], ["Bleach"])
        self.assertEqual(payload["skipped"][0]["detail"], "Conflicting library ID")
        self.assertEqual(
            {x["title"]: x["status"] for x in payload["checked"]},
            {"Bleach": "skipped", "Frieren": "updated", "Your Name": "synced"},
        )

        now = datetime.now(UTC)
        status = watched_push.get_sync_status("stremio", {
            "watched_sync_enabled": True,
            "watched_synced_at": now,
            "watched_sync_status": "partial",
            "watched_sync_counts": {"titles": 3, "written": 1, "titles_updated": 1, "skipped_foreign": 1},
            "watched_sync_items": payload,
        })
        self.assertEqual(status["last"]["items"]["skipped"][0]["title"], "Bleach")

        app = create_app()
        async with app.test_request_context("/configure"):
            html = await render_template(
                "playback_accounts.html",
                playback_split=True,
                playback_owner=True,
                nuvio_watched_sync_available=True,
                playback_grants={
                    "stremio": {
                        "profile_name": "Master", "login_enabled": True, "watched_sync_enabled": True,
                        "watched_synced_at": now, "watched_sync_status": "partial",
                        "watched_sync_counts": {"titles": 3, "written": 1, "titles_updated": 1, "skipped_foreign": 1},
                        "watched_sync_items": payload,
                    },
                },
            )
        self.assertIn("Skipped: Bleach (Conflicting library ID).", html)
        self.assertIn('data-watched-bucket="checked"', html)
        self.assertIn('data-watched-bucket="updated"', html)
        self.assertIn('data-watched-bucket="skipped"', html)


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
