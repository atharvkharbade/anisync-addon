import tests  # noqa: F401  isort: skip

import json
import unittest
from contextlib import nullcontext
from unittest.mock import AsyncMock, Mock, patch

import httpx

from app.api import simkl
from app.services import db, simkl_scrobble, simkl_writes
from app.services.progress_sync import ResolvedIds
from config import Config

_PLAYED = {"content_type": "series", "current_time": 801, "duration": 1000, "threshold": 80, "parsed": {"episode": 7}}
_IDS = ResolvedIds("1", "2", "3", "4")


class SimklScrobbleTests(unittest.IsolatedAsyncioTestCase):
    async def test_v1_and_v2_requests_and_pause_do_not_mark_watched(self):
        requests = []

        def send(request):
            requests.append(request)
            return httpx.Response(200, json={"action": "pause"})

        client = httpx.AsyncClient(transport=httpx.MockTransport(send))
        self.addAsyncCleanup(client.aclose)
        with (
            patch.object(simkl, "get_client", return_value=client),
            patch.multiple(Config, SIMKL_CLIENT_ID="v1-id", SIMKL_V2_CLIENT_ID="v2-id"),
            patch.object(db, "get_or_refresh_simkl_token", AsyncMock(return_value="simkl_at_new")),
            patch.object(db, "reset_simkl_error_counter"),
            patch.object(simkl_scrobble, "simkl_write_lease", return_value=nullcontext()),
        ):
            for token in ("v1", "simkl_at_previous"):
                user = {"uid": "uid", "simkl_id": "linked", "simkl_access_token": token}
                result = await simkl_scrobble.sync_scrobble(user, _IDS, _PLAYED, "stop", Mock())
                self.assertEqual((result.status, result.reason), ("skipped", "playback saved"))
        self.assertEqual([request.url.params["client_id"] for request in requests], ["v1-id", "v2-id"])
        self.assertEqual([request.headers["Authorization"] for request in requests], ["Bearer v1", "Bearer simkl_at_new"])
        for request in requests:
            self.assertEqual(request.method, "POST")
            self.assertEqual(request.url.path, "/scrobble/stop")
            self.assertEqual(request.url.params["min_progress"], "80")
            self.assertEqual(json.loads(request.content), {
                "progress": 80.1,
                "anime": {"ids": {"kitsu": "1", "mal": "2", "anilist": "3", "simkl": 4}},
                "episode": {"number": 7},
            })

    async def test_stop_duplicate_and_lock_collision_but_other_400_remains_error(self):
        response = AsyncMock(side_effect=[
            httpx.Response(409),
            httpx.Response(400, json={"error": "RATE_LIMIT"}),
            httpx.Response(429, json={"error": "user_limit_exceeded"}),
            httpx.Response(400, json={"error": "unrecognized"}, request=httpx.Request("POST", "https://api.simkl.com")),
        ])
        with patch.object(simkl, "_request", response):
            self.assertEqual(await simkl.scrobble("v1", "stop", {}, min_progress=90), "scrobble")
            for collision in (True, False):
                with self.assertRaises(simkl.SimklScrobbleLimitedError) as error:
                    await simkl.scrobble("v1", "stop", {}, min_progress=90)
                self.assertEqual(error.exception.collision, collision)
            with self.assertRaises(httpx.HTTPStatusError):
                await simkl.scrobble("v1", "start", {}, min_progress=90)

    async def test_collision_retries_stop_once_and_final_throttle_does_not_reset_auth(self):
        api = AsyncMock(side_effect=[
            simkl.SimklScrobbleLimitedError(collision=True), simkl.SimklScrobbleLimitedError(collision=False),
        ])
        user = {"uid": "uid", "simkl_access_token": "v1"}
        with (
            patch.object(simkl_scrobble, "simkl_write_lease", return_value=nullcontext()),
            patch.object(simkl, "scrobble", api),
            patch.object(simkl_scrobble.asyncio, "sleep", AsyncMock()) as sleep,
            patch.object(db, "reset_simkl_error_counter") as reset,
        ):
            result = await simkl_scrobble.sync_scrobble(user, _IDS, _PLAYED, "stop", Mock())
        self.assertEqual(result.reason, "rate limited")
        self.assertEqual(api.await_count, 2)
        sleep.assert_awaited_once_with(2)
        reset.assert_not_called()

    async def test_unlisted_and_movies_do_not_scrobble(self):
        user = {"uid": "uid", "simkl_access_token": "v1", "sync_unlisted": False}
        with (
            patch.object(simkl_scrobble, "simkl_write_lease", return_value=nullcontext()),
            patch.object(simkl_scrobble, "get_simkl_membership", AsyncMock(return_value=[])) as membership,
            patch.object(simkl, "scrobble", AsyncMock()) as api,
        ):
            result = await simkl_scrobble.sync_scrobble(user, _IDS, _PLAYED, "start", Mock())
            self.assertEqual(result.reason, "not on list and sync_unlisted off")
            result = await simkl_scrobble.sync_scrobble(
                user, _IDS, {**_PLAYED, "content_type": "movie"}, "stop", Mock()
            )
            self.assertEqual(result.reason, "invalid playback")
        membership.assert_awaited_once_with("uid", "v1")
        api.assert_not_awaited()

    async def test_library_history_preserves_specific_seasons_and_episodes(self):
        with patch.object(simkl, "_request", AsyncMock(return_value=httpx.Response(
            200, json={"not_found": {}}, request=httpx.Request("POST", "https://api.simkl.com")
        ))) as request:
            self.assertTrue(await simkl.sync_history(
                "v1", "1", None, None, 8, "series", episodes=[(2, 3), (2, 8), (3, 1)]
            ))
        self.assertEqual(
            request.call_args.kwargs["json"]["shows"][0]["seasons"],
            [{"number": 2, "episodes": [{"number": 3}, {"number": 8}]}, {"number": 3, "episodes": [{"number": 1}]}],
        )

    async def test_linked_account_lease_is_shared_by_distinct_uids(self):
        with (
            patch.object(simkl_writes, "wait_for_write_lease", AsyncMock(return_value="owner")) as claim,
            patch.object(simkl_writes, "release_write_lease") as release,
        ):
            for uid in ("first", "second"):
                async with simkl_writes.simkl_write_lease({"uid": uid, "simkl_id": "account"}, wait=0):
                    pass
        self.assertEqual([call.args for call in claim.await_args_list], [("simkl_write:account", 0)] * 2)
        self.assertEqual([call.args for call in release.call_args_list], [("simkl_write:account", "owner")] * 2)
