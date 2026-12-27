import tests  # noqa: F401  isort: skip

import base64
import hashlib
import unittest
from contextlib import contextmanager, nullcontext
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

from app.api import simkl
from app.factory import create_app
from app.lib.simkl_credentials import SIMKL_V2_GRANT_FIELDS
from app.routes.auth import simkl as routes
from app.routes.ui import routes as ui_routes
from app.services import db
from config import Config

URI = "https://beta.example.org/simkl-callback"
GRANT = {
    "access_token": "simkl_at_new",
    "refresh_token": "simkl_rt_new",
    "expires_in": 604800,
    "scope": "media:read media:write",
}


class TestOAuthRoutes(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.app = create_app()
        self.session = {}
        self.attempts = {}
        fixtures = (
            patch.object(routes, "session", self.session),
            patch.object(routes, "start_tracker_attempt", side_effect=self._start_attempt),
            patch.object(routes, "consume_tracker_attempt", side_effect=self._consume_attempt),
            patch.object(routes, "flash", new_callable=AsyncMock),
            patch.object(routes.simkl_api, "get_user_details", AsyncMock(return_value={"account": {"id": 321}})),
            patch.object(routes, "invalidate_user_watchlist_cache"),
            patch.object(routes, "clear_simkl_membership"),
            patch.object(Config, "SIMKL_AUTH_V2_ENABLED", True),
            patch.object(Config, "SIMKL_V2_CLIENT_ID", "v2-id"),
            patch.object(Config, "SIMKL_CLIENT_ID", "v1-id"),
            patch.object(Config, "PROTOCOL", "https"),
            patch.object(Config, "REDIRECT_URL", "beta.example.org"),
        )
        for fixture in fixtures:
            fixture.start()
            self.addCleanup(fixture.stop)

    def _start_attempt(self, _session, _provider, _intent, **fields):
        state = f"state-{getattr(self, 'attempt_sequence', 0)}"
        self.attempt_sequence = getattr(self, "attempt_sequence", 0) + 1
        self.attempts[state] = fields
        return state

    def _consume_attempt(self, _session, _provider, state):
        return self.attempts.pop(state, None)

    @contextmanager
    def _resolve(self, original, save):
        updated = original.copy()
        yield "uid", updated
        save("simkl", original, updated)

    async def _authorize(self):
        async with self.app.test_request_context("/authorize-simkl"):
            response = await routes.authorize_simkl.__wrapped__()
        location = urlsplit(response.location)
        return location.path, {key: values[0] for key, values in parse_qs(location.query).items()}

    async def _callback(self, **query):
        async with self.app.test_request_context(f"/simkl-callback?{urlencode(query)}"):
            return await routes.simkl_callback.__wrapped__()

    async def test_v2_authorize_parameters_and_writable_grant(self):
        path, params = await self._authorize()
        attempt = self.attempts[params["state"]]
        verifier = attempt["verifier"]
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        self.assertEqual(path, "/oauth2/authorize")
        self.assertEqual(
            params,
            {
                "response_type": "code",
                "client_id": "v2-id",
                "redirect_uri": URI,
                "scope": "media:read media:write",
                "state": params["state"],
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            },
        )
        self.assertEqual(len(verifier), 43)
        previous = {
            "simkl_access_token": "simkl_at_old",
            "simkl_refresh_token": "simkl_rt_old",
            "simkl_needs_reconnect": True,
            "simkl_reconnect_reason": "insufficient_scope",
        }
        save = MagicMock()
        with (
            patch.object(routes, "resolve_or_create_user", return_value=self._resolve(previous, save)),
            patch.object(simkl, "exchange_v2_code", AsyncMock(return_value=GRANT)) as exchange,
            patch.object(routes, "schedule_simkl_revocation") as revoke,
            patch.object(Config, "SIMKL_AUTH_V2_ENABLED", False),
            patch.object(Config, "REDIRECT_URL", "changed-after-authorize.example"),
        ):
            response = await self._callback(state=params["state"], iss="https://simkl.com", code="unused-test-code")
        self.assertTrue(response.location.endswith("/configure#accounts"))
        exchange.assert_awaited_once_with("unused-test-code", verifier, URI)
        saved = save.call_args.args[2]
        self.assertEqual(saved["simkl_token_version"], "v2")
        self.assertEqual(saved["simkl_refresh_token"], "simkl_rt_new")
        self.assertEqual(saved["simkl_scope"], GRANT["scope"])
        self.assertIn("simkl_expires_at", saved)
        self.assertIn("simkl_refresh_expires_at", saved)
        self.assertNotIn("simkl_needs_reconnect", saved)
        self.assertNotIn(params["state"], self.attempts)
        revoke.assert_called_once_with("simkl_rt_old")

    async def test_wrong_state_missing_issuer_wrong_issuer_and_denial_never_exchange(self):
        bad_callbacks = (
            {"state": "wrong", "iss": "https://simkl.com", "code": "code"},
            {"code": "code"},
            {"iss": "https://simkl.com/", "code": "code"},
            {"iss": "https://simkl.com", "error": "something_unknown", "code": "code"},
        )
        with patch.object(simkl, "exchange_v2_code", AsyncMock()) as exchange:
            for overrides in bad_callbacks:
                _, params = await self._authorize()
                await self._callback(**({"state": params["state"]} | overrides))
            exchange.assert_not_awaited()
        routes.flash.assert_awaited_with("Simkl sign-in cancelled.", "info")

    async def test_read_only_grant_stays_connected_and_sets_flag(self):
        _, params = await self._authorize()
        save = MagicMock()
        with (
            patch.object(routes, "resolve_or_create_user", return_value=self._resolve({}, save)),
            patch.object(simkl, "exchange_v2_code", AsyncMock(return_value=GRANT | {"scope": "media:read"})),
        ):
            await self._callback(state=params["state"], iss="https://simkl.com", code="code")
        saved = save.call_args.args[2]
        self.assertEqual(saved["simkl_access_token"], GRANT["access_token"])
        self.assertTrue(saved["simkl_needs_reconnect"])
        self.assertEqual(saved["simkl_reconnect_reason"], "read_only_scope")

    async def test_v1_login_consumes_the_attempt_and_clears_v2(self):
        user = dict.fromkeys(SIMKL_V2_GRANT_FIELDS, True) | {"simkl_refresh_token": "simkl_rt_previous"}
        save = MagicMock()
        with (
            patch.object(Config, "SIMKL_AUTH_V2_ENABLED", False),
            patch.object(routes, "resolve_or_create_user", return_value=self._resolve(user, save)),
            patch.object(simkl, "get_access_token", AsyncMock(return_value="legacy-token")) as exchange,
            patch.object(routes, "schedule_simkl_revocation") as revoke,
        ):
            path, params = await self._authorize()
            self.assertEqual(path, "/oauth/authorize")
            self.assertEqual(params["client_id"], "v1-id")
            self.assertEqual(params["redirect_uri"], URI)
            self.assertNotIn("code_challenge", params)
            self.assertEqual(self.attempts[params["state"]]["version"], "v1")
            await self._callback(state=params["state"], code="code")
        exchange.assert_awaited_once_with("code")
        self.assertEqual(save.call_args.args[2]["simkl_access_token"], "legacy-token")
        self.assertTrue(set(SIMKL_V2_GRANT_FIELDS).isdisjoint(save.call_args.args[2]))
        revoke.assert_called_once_with("simkl_rt_previous")

    async def test_disconnect_clears_membership_and_revokes_v2_grant(self):
        self.session["user"] = {"uid": "uid"}
        user = {"uid": "uid", "simkl_id": "321", "simkl_access_token": "simkl_at_old", "simkl_refresh_token": "simkl_rt_old"}
        from config import Config

        same_origin = {"Host": Config.REDIRECT_URL, "Origin": f"{Config.PROTOCOL}://{Config.REDIRECT_URL}"}
        async with self.app.test_request_context("/disconnect-simkl", method="POST", headers=same_origin):
            with (
                patch.object(routes, "owning_user", return_value=user),
                patch.object(routes, "has_login", return_value=False),
                patch.object(routes, "save_tracker_connection", return_value=True),
                patch.object(routes, "schedule_simkl_revocation") as revoke,
            ):
                await routes.disconnect_simkl.__wrapped__()
        revoke.assert_called_once_with("simkl_rt_old")
        routes.clear_simkl_membership.assert_called_once_with("uid")
        self.assertNotIn("simkl_access_token", user)
        self.assertNotIn("simkl_refresh_token", user)

    async def test_delete_uses_only_the_authenticated_uid(self):
        self.session["user"] = {"uid": "uid"}
        user = {"uid": "uid", "simkl_id": "321", "manifest_token": "alias", "simkl_refresh_token": "simkl_rt_old"}
        users = MagicMock()
        database = MagicMock()
        from config import Config

        same_origin = {"Host": Config.REDIRECT_URL, "Origin": f"{Config.PROTOCOL}://{Config.REDIRECT_URL}"}
        async with self.app.test_request_context("/delete-account", method="POST", headers=same_origin):
            with (
                patch.object(ui_routes, "session", self.session),
                patch.object(ui_routes, "owning_user", return_value=user),
                patch.object(ui_routes, "account_lock", return_value=nullcontext()),
                patch.object(ui_routes, "transfer_in_progress", return_value=False),
                patch.object(ui_routes, "account_cache_keys", return_value=["uid", "alias"]),
                patch.object(ui_routes, "schedule_simkl_revocation") as revoke,
                patch.object(db, "users_collection", users),
                patch.object(db, "db", database),
            ):
                await ui_routes.delete_account.__wrapped__()
        revoke.assert_called_once_with("simkl_rt_old")
        users.delete_one.assert_called_once_with({"uid": "uid"})
        database.get_collection.assert_any_call("simkl_membership_cache")


class TestOAuthTransport(unittest.IsolatedAsyncioTestCase):
    async def test_v2_basic_auth_and_forms_and_resource_client(self):
        requests = []

        def send(request):
            requests.append(request)
            return httpx.Response(200, json=GRANT)

        client = httpx.AsyncClient(transport=httpx.MockTransport(send))
        self.addAsyncCleanup(client.aclose)
        with (
            patch.object(simkl, "get_client", return_value=client),
            patch.object(Config, "SIMKL_V2_CLIENT_ID", "server-id"),
            patch.object(Config, "SIMKL_V2_CLIENT_SECRET", "server-secret"),
        ):
            await simkl.exchange_v2_code("code", "verifier", URI)
            await simkl.refresh_access_token("simkl_rt_new")
            await simkl.revoke_refresh_token("simkl_rt_new")
            await simkl.get_user_details("simkl_at_new")
        exchange, refresh, revoke, settings = requests
        for oauth_request in (exchange, refresh, revoke):
            self.assertEqual(
                oauth_request.headers["Authorization"],
                "Basic " + base64.b64encode(b"server-id:server-secret").decode(),
            )
            self.assertEqual(oauth_request.headers["Content-Type"], "application/x-www-form-urlencoded")
            self.assertEqual(oauth_request.url.params["client_id"], "server-id")
        self.assertEqual(exchange.url.path, "/oauth2/token")
        self.assertEqual(
            parse_qs(exchange.content.decode()),
            {
                "grant_type": ["authorization_code"],
                "code": ["code"],
                "code_verifier": ["verifier"],
                "redirect_uri": [URI],
            },
        )
        self.assertEqual(refresh.url.path, "/oauth2/token")
        self.assertEqual(parse_qs(refresh.content.decode())["grant_type"], ["refresh_token"])
        self.assertEqual(revoke.url.path, "/oauth2/revoke")
        self.assertEqual(parse_qs(revoke.content.decode())["token"], ["simkl_rt_new"])
        self.assertEqual(settings.headers["Authorization"], "Bearer simkl_at_new")
        self.assertEqual(settings.headers["simkl-api-key"], "server-id")

    def test_resource_errors_are_classified_by_code_and_version(self):
        request = httpx.Request("GET", "https://api.simkl.com/users/settings")

        def response(status, error):
            return httpx.Response(status, request=request, json={"error": error, "message": "private message"})

        with self.assertRaises(simkl.SimklTokenInvalidError):
            simkl._raise_for_status(response(401, "invalid_token"), "simkl_at_new")
        with self.assertLogs("anisync.auth", "ERROR"), self.assertRaises(httpx.HTTPStatusError):
            simkl._raise_for_status(response(401, "user_token_required"), "simkl_at_new")
        with self.assertRaises(httpx.HTTPStatusError):
            simkl._raise_for_status(response(403, "invalid_token"), "simkl_at_new")
        with self.assertRaises(simkl.SimklTokenInvalidError):
            simkl._raise_for_status(response(403, "generic"), "v1")
        with self.assertRaises(simkl.SimklScopeError) as scope:
            simkl._raise_for_status(response(403, "oauth2_token_required"), "v1")
        self.assertEqual(scope.exception.reason, "legacy_login")
