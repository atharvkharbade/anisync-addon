import tests  # noqa: F401  isort: skip

import json
import unittest
from contextlib import nullcontext
from base64 import urlsafe_b64encode
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import httpx

from app.api import nuvio
from app.factory import create_app
from app.routes.auth import nuvio as routes
from app.services import nuvio_user_auth
from app.services.recommendations import playback_history
from app.services.crypto import decrypt_credential
from config import Config

ACCOUNT = "11111111-1111-4111-8111-111111111111"
PROFILE = "22222222-2222-4222-8222-222222222222"
SESSION = "33333333-3333-4333-8333-333333333333"
ISSUER = "https://api.nuvio.tv"
KEY = "sb_publishable_for-tests"
GRANT = {
    "_id": "user", "link_id": "link", "identity": "identity", "account_id": ACCOUNT,
    "profile_id": PROFILE, "profile_index": 2, "session_id": SESSION, "refresh_token": "old",
    "refresh_revision": "v1", "issuer": ISSUER,
}


def jwt(session: str) -> str:
    payload = urlsafe_b64encode(json.dumps({"session_id": session}).encode()).decode().rstrip("=")
    return f"header.{payload}.signature"


class NuvioTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        for item in (patch.object(Config, "NUVIO_BASE_URL", ISSUER), patch.object(Config, "NUVIO_PUBLISHABLE_KEY", KEY)):
            item.start()
            self.addCleanup(item.stop)
        self.addCleanup(nuvio_user_auth._access.clear)

    async def test_empty_profile_list_is_profile_one_and_only_accepts_the_default_identity(self):
        with patch.object(nuvio, "_rpc", AsyncMock(return_value=[])):
            profiles = await nuvio.profiles("access", ACCOUNT)
        self.assertEqual(profiles, [nuvio.Profile(nuvio.DEFAULT_PROFILE_ID, 1, "Default", False, False)])
        self.assertEqual(nuvio.select_profile(profiles, 1, nuvio.DEFAULT_PROFILE_ID), profiles[0])
        with self.assertRaises(nuvio.ProfileUnavailable):
            nuvio.select_profile(profiles, 1, PROFILE)
        with self.assertRaises(nuvio.ProfileUnavailable):
            nuvio.select_profile(profiles, 2, nuvio.DEFAULT_PROFILE_ID)

    async def test_refresh_retries_the_same_token_once_after_an_http_timeout(self):
        requests = []

        def upstream(request):
            requests.append(json.loads(request.content))
            if len(requests) % 2:
                raise httpx.ReadTimeout("rotated upstream", request=request)
            return httpx.Response(200, json={
                "access_token": jwt(SESSION), "refresh_token": "rotated", "expires_in": 604800,
            })

        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
            with patch.object(nuvio, "get_client", return_value=client):
                result = await nuvio.refresh("previous")
        self.assertEqual(requests, [{"refresh_token": "previous"}] * 2)
        self.assertEqual((result.refresh_token, result.expires_in), ("rotated", 604800))

    async def test_refresh_retry_stops_on_second_timeout_and_does_not_retry_rejection(self):
        for error, calls in ((nuvio.RequestTimeout, 2), (nuvio.RejectedRefresh, 1), (nuvio.NuvioError, 1)):
            with self.subTest(error=error), patch.object(nuvio, "_request", AsyncMock(side_effect=error)) as request:
                with self.assertRaises(error):
                    await nuvio.refresh("previous")
                self.assertEqual(request.await_count, calls)

    async def test_handoff_authenticates_both_tokens_and_requires_same_session(self):
        upstream_calls = []
        rotated_jwt = jwt(SESSION)

        def upstream(request):
            upstream_calls.append(request)
            if request.url.path == "/auth/v1/token":
                return httpx.Response(200, json={"access_token": rotated_jwt, "refresh_token": "new-token", "expires_in": 60})
            return httpx.Response(200, json={"id": ACCOUNT})

        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
            with patch.object(nuvio, "get_client", return_value=client):
                result, session = await nuvio.handoff(jwt(SESSION), "old-token", ACCOUNT)
                self.assertEqual((result.refresh_token, session), ("new-token", SESSION))
                rotated_jwt = jwt(PROFILE)
                with self.assertRaises(nuvio.InvalidSession):
                    await nuvio.handoff(jwt(SESSION), "old-token", ACCOUNT)
        self.assertEqual(upstream_calls[0].url.params["grant_type"], "refresh_token")
        self.assertEqual(upstream_calls[1].headers["Authorization"], f"Bearer {jwt(SESSION)}")
        self.assertTrue(all(request.headers["apikey"] == KEY for request in upstream_calls))

    async def test_connect_rechecks_default_profile_and_keeps_only_rotated_refresh(self):
        app = create_app()
        selected = nuvio.Profile(nuvio.DEFAULT_PROFILE_ID, 1, "Default", False, False)
        session = {"nuvio_attempt_binding": "browser"}
        attempts = MagicMock()
        outbound_session = nuvio.AccessSession("rotated-access", "rotated-refresh", 3600)
        with (
            patch.object(Config, "REDIRECT_URL", "anisync.test"),
            patch.object(Config, "PROTOCOL", "https"),
            patch.object(routes, "session", session),
            patch("app.routes.auth.playback.session", session),
            patch.object(routes, "limit_attempt", return_value=True),
            patch.object(routes.db, "get_collection", return_value=attempts),
            patch.object(routes, "bind", return_value=("user", True, True)) as bind,
            patch.object(routes, "grants") as grants,
            patch.object(routes, "refresh_recommendations"),
            patch.object(nuvio, "get_user", AsyncMock(return_value={"id": ACCOUNT, "email": "name@example.com"})),
            patch.object(nuvio, "profiles", AsyncMock(return_value=[selected])) as profiles,
            patch.object(nuvio, "handoff", AsyncMock(return_value=(outbound_session, SESSION))),
        ):
            grants.return_value.find_one.return_value = {"link_id": "link"}
            response = await app.test_client().post("/connect-nuvio", headers={
                "Origin": "https://anisync.test", "Host": "anisync.test",
            }, json={
                "profile_index": 1, "profile_id": nuvio.DEFAULT_PROFILE_ID, "access_token": "browser-access",
                "refresh_token": "browser-refresh", "attempt": "one-use",
            })
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("rotated-", await response.get_data(as_text=True))
        profiles.assert_awaited_once_with("browser-access", ACCOUNT)
        stored = bind.call_args.args[2]
        self.assertEqual(decrypt_credential(stored["refresh_token"]), "rotated-refresh")
        self.assertEqual(stored["profile_id"], nuvio.DEFAULT_PROFILE_ID)
        self.assertEqual(stored["profile_index"], 1)
        self.assertEqual(stored["email_hint"], "n***@example.com")
        self.assertNotIn("access_token", stored)
        self.assertEqual(session["playback_auth"]["provider"], "nuvio")

    async def test_refresh_persists_rotation_without_persisting_access_token(self):
        collection = MagicMock()
        collection.find_one.return_value = GRANT
        collection.update_one.return_value.matched_count = 1
        rotated = nuvio.AccessSession(jwt(SESSION), "new-token", 3600)
        with (
            patch.object(nuvio_user_auth, "grants", return_value=collection),
            patch.object(nuvio_user_auth, "wait_for_write_lease", AsyncMock(return_value="worker")) as claim,
            patch.object(nuvio_user_auth, "release_write_lease") as release,
            patch.object(nuvio, "refresh", AsyncMock(return_value=rotated)) as refresh,
        ):
            self.assertEqual(await nuvio_user_auth.access_token(GRANT), rotated.access_token)
            self.assertEqual(await nuvio_user_auth.access_token(GRANT), rotated.access_token)
        claim.assert_awaited_once()
        refresh.assert_awaited_once_with("old")
        release.assert_called_once_with("nuvio-refresh:user", "worker")
        where, update = collection.update_one.call_args.args
        self.assertEqual(where["refresh_revision"], "v1")
        self.assertEqual(decrypt_credential(update["$set"]["refresh_token"]), "new-token")
        self.assertNotIn("access_token", update["$set"])

    async def test_refresh_temporary_failure_differs_from_rejection(self):
        collection = MagicMock()
        with (
            patch.object(nuvio_user_auth, "grants", return_value=collection),
            patch.object(nuvio_user_auth, "expire") as expire,
            patch.object(nuvio, "refresh", AsyncMock(side_effect=[nuvio.NuvioError(), nuvio.RejectedRefresh()])),
        ):
            with self.assertRaises(nuvio.NuvioError):
                await nuvio_user_auth._refresh_current(GRANT)
            self.assertIn("refresh_retry_at", collection.update_one.call_args.args[1]["$set"])
            expire.assert_not_called()
            with self.assertRaises(nuvio.RejectedRefresh):
                await nuvio_user_auth._refresh_current(GRANT)
            expire.assert_called_once_with("nuvio", GRANT, conditions={"refresh_revision": "v1"})

    async def test_install_primary_requires_confirmation_and_reinstalls_legacy_host(self):
        primary = nuvio.Profile(SESSION, 1, "Main", False, False)
        shared = nuvio.Profile(PROFILE, 2, "Shared", True, False)
        user = {"uid": "user", "manifest_token": "private", "allow_legacy_uid": False}
        with (
            patch.object(nuvio, "profiles", AsyncMock(return_value=[primary, shared])),
            patch.object(nuvio, "addon_rows", AsyncMock(side_effect=[
                [{"id": "a", "url": "https://OLD.test:443/private/manifest.json", "sort_order": 2}],
                [{"id": "b", "url": "https://new.test/private/manifest.json", "sort_order": 2}],
            ])) as rows,
            patch.object(nuvio, "remove_addon", AsyncMock()) as remove,
            patch.object(routes, "mark_install_delivered"),
            patch.object(nuvio, "insert_addon", AsyncMock()) as insert,
            patch.object(routes, "claim_write_lease", return_value="lease"),
            patch.object(routes, "account_lock", return_value=nullcontext()),
            patch.object(routes, "target_uid", return_value="user"),
            patch.object(routes, "exact_user", return_value=user),
            patch.object(routes, "grants", return_value=MagicMock()),
            patch.object(routes, "release_write_lease"),
            patch.object(Config, "PROTOCOL", "https"),
            patch.object(Config, "REDIRECT_URL", "new.test"),
            patch.object(Config, "ADDON_LEGACY_HOSTS", ("old.test",)),
        ):
            reply, _, _ = await routes._install("access", GRANT, user, "")
            self.assertEqual(reply["result"], "confirm_primary")
            rows.assert_not_awaited()
            result, _, _ = await routes._install("access", GRANT, user, reply["confirmation"])
        self.assertEqual(result["result"], "reinstalled")
        self.assertEqual(rows.await_count, 2)
        self.assertEqual(remove.await_args.args[2], 1)
        insert.assert_awaited_once_with("access", ACCOUNT, 1, "https://new.test/private/manifest.json", 2)

    async def test_remove_requires_exact_profile_row_and_delete_confirmation(self):
        row = {"id": "one", "sort_order": 7}
        with patch.object(nuvio, "_request", AsyncMock(return_value=[])) as request:
            with self.assertRaises(nuvio.NuvioError):
                await nuvio.remove_addon("access", ACCOUNT, 2, row)
        self.assertEqual(request.await_args.args, ("DELETE", "/rest/v1/addons"))
        self.assertEqual(request.await_args.kwargs["params"], {
            "select": "id", "user_id": f"eq.{ACCOUNT}", "profile_id": "eq.2",
            "id": "eq.one", "sort_order": "eq.7",
        })

    async def test_reinstall_restores_old_row_or_recognizes_lost_response(self):
        user = {"uid": "user", "manifest_token": "private"}
        url = routes.manifest_url(user)
        old = {"id": "a", "url": url, "sort_order": 2, "enabled": False, "name": "Original"}
        new = {"id": "b", "url": url, "sort_order": 2}
        for reads, expected in [([[], [old]], "restored"), ([[new]], "reinstalled"), ([[old]], "reinstall_failed")]:
            with (
                self.subTest(expected=expected),
                patch.object(nuvio, "remove_addon", AsyncMock()),
                patch.object(nuvio, "insert_addon", AsyncMock(side_effect=[TimeoutError(), None])) as insert,
                patch.object(nuvio, "addon_rows", AsyncMock(side_effect=reads)),
            ):
                result = await routes._reinstall("access", ACCOUNT, 1, user, old)
                self.assertEqual(result, expected)
                if expected == "restored":
                    insert.assert_awaited_with("access", ACCOUNT, 1, url, 2, name="Original", enabled=False)
                else:
                    self.assertEqual(insert.await_count, 1)

    def test_install_duplicate_matches_only_this_users_token_or_uid_on_configured_hosts(self):
        user = {"uid": "uid", "manifest_token": "token", "allow_legacy_uid": False}
        with (
            patch.object(Config, "PROTOCOL", "https"),
            patch.object(Config, "REDIRECT_URL", "new.test"),
            patch.object(Config, "ADDON_LEGACY_HOSTS", ("old.test",)),
        ):
            for host in ("new.test", "old.test"):
                self.assertTrue(routes._installed([{"url": f"https://{host}/token/manifest.json"}], user))
                # A uid link stops working after a link reset, so it no longer counts as installed
                self.assertFalse(routes._installed([{"url": f"https://{host}/uid/manifest.json"}], user))
                legacy = user | {"allow_legacy_uid": True}
                self.assertTrue(routes._installed([{"url": f"https://{host}/uid/manifest.json"}], legacy))
            self.assertFalse(routes._installed([{"url": "https://other.test/token/manifest.json"}], user))
            self.assertFalse(routes._installed([{"url": "https://old.test/other/manifest.json"}], user))

    async def test_watched_is_paged_without_overstating_completeness(self):
        selected = nuvio.Profile(PROFILE, 2, "Personal", True, False)
        watched = {"content_id": "anilist:9", "content_type": "series", "season": 1, "episode": 3, "watched_at": 1700000000000}
        progress = {
            "content_id": "mal:14", "content_type": "movie", "position": 9,
            "duration": 10, "last_watched": 1700000000000,
        }

        async def with_access(_grant, operation):
            return await operation("access")

        with (
            patch.object(nuvio_user_auth, "with_access", side_effect=with_access),
            patch.object(nuvio, "profiles", AsyncMock(return_value=[selected])),
            patch.object(nuvio, "watch_progress", AsyncMock(return_value=[progress] * nuvio.PROGRESS_LIMIT)),
            patch.object(nuvio, "watched_page", AsyncMock(side_effect=[[watched] * nuvio.PAGE_SIZE, [watched]])) as pages,
        ):
            result = await playback_history._fetch_nuvio(GRANT)
        self.assertEqual([call.args for call in pages.await_args_list], [("access", 2, 1), ("access", 2, 2)])
        self.assertFalse(result.complete)
        self.assertEqual(result.rows[0]["status"], "watching")
        self.assertEqual(result.rows[-1]["status"], "completed")
        self.assertEqual(result.rows[-1]["updated_at"], datetime.fromtimestamp(1700000000, UTC))

    async def test_a_few_hundred_progress_rows_count_as_complete(self):
        # 200 used to be the cap, so active accounts never had complete history and got no theme rows.
        selected = nuvio.Profile(PROFILE, 2, "Personal", True, False)
        progress = {
            "content_id": "mal:14", "content_type": "movie", "position": 9,
            "duration": 10, "last_watched": 1700000000000,
        }

        async def with_access(_grant, operation):
            return await operation("access")

        with (
            patch.object(nuvio_user_auth, "with_access", side_effect=with_access),
            patch.object(nuvio, "profiles", AsyncMock(return_value=[selected])),
            patch.object(nuvio, "watch_progress", AsyncMock(return_value=[progress] * 368)) as pulled,
            patch.object(nuvio, "watched_page", AsyncMock(return_value=[])),
        ):
            result = await playback_history._fetch_nuvio(GRANT)
        self.assertGreater(nuvio.PROGRESS_LIMIT, 368)
        self.assertTrue(result.complete)
        self.assertEqual(pulled.await_count, 1)
