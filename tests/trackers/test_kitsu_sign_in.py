import tests  # noqa: F401  isort: skip

import asyncio
import unittest
from contextlib import nullcontext
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, quote_plus

import httpx
import mongomock
from pymongo.errors import DuplicateKeyError

from app.api import kitsu as api
from app.api import kitsu as kitsu_api
from app.factory import create_app
from app.routes.auth import kitsu as kitsu_routes
from app.routes.auth import kitsu as routes
from app.services import kitsu_auth, kitsu_user_auth
from app.services.db import kitsu_grants, tokens
from app.services.http import PersistentAsyncClient
from config import Config

ORIGIN = "https://anisync.test:8443"
UID = "kitsu-test-uid"
PASSWORD = "Fake secret + & password"
PROFILE = {"id": "55", "username": "kitsu-user", "avatar": "https://media.kitsu.app/avatar.jpg"}
TOKEN_DATA = {"access_token": "mock-access", "refresh_token": "mock-refresh", "expires_in": 2592000}


class TestLogin(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.app = create_app()
        self.session = {"user": {"uid": UID}}
        self.user = {"uid": UID, "mal_access_token": "mal"}
        for fixture in (
            patch.object(routes, "session", self.session),
            patch.object(routes, "owning_user", side_effect=lambda browser: self.user if browser.get("user") else None),
            patch.object(routes, "_allowed_attempt", return_value=True),
            patch.object(routes, "get_kitsu_grant", return_value=None),
            patch.object(Config, "PROTOCOL", "https"),
            patch.object(Config, "REDIRECT_URL", "anisync.test:8443"),
            patch.object(Config, "LOG_ACCESS", "on"),
        ):
            fixture.start()
            self.addCleanup(fixture.stop)

    async def test_standalone_signin_keeps_the_previous_guest_install(self):
        from app.services.db import db

        self.session["user"] = {"uid": "guest-original", "is_guest": True}
        users = MagicMock()
        users.find_one.return_value = None
        grants = MagicMock()
        with (
            patch.object(db, "get_collection", return_value=users),
            patch.object(routes, "grants", return_value=grants),
            patch.object(api, "password_login", AsyncMock(return_value=TOKEN_DATA)),
            patch.object(api, "get_self", AsyncMock(return_value=PROFILE)),
            patch("app.services.db.playback_grants.remember_tracker_authority"),
            # Every collection is the same mock here; keep the identity lock's lease out of users.delete_one.
            patch("app.services.db.playback_grants.account_lock", return_value=nullcontext()),
        ):
            response = await self.app.test_client().post(
                "/signin-kitsu",
                headers={"Host": "anisync.test:8443", "Origin": ORIGIN},
                json={"username": "fixture", "password": PASSWORD},
            )
        self.assertEqual(response.status_code, 200)
        users.delete_one.assert_not_called()
        new_user = users.insert_one.call_args.args[0]
        self.assertEqual(self.session["user"]["uid"], new_user["uid"])
        self.assertEqual(new_user["kitsu_user_id"], PROFILE["id"])
        self.assertNotEqual(new_user["uid"], "guest-original")

    async def test_settings_signin_rejects_an_unlinked_kitsu_identity(self):
        from app.routes.auth.access import remember_settings_target
        from app.services.db import db

        remember_settings_target(self.session, "expected-user")
        users = MagicMock()
        users.find_one.return_value = None
        with (
            patch.object(db, "get_collection", side_effect=lambda name: users if name == "users" else MagicMock(find_one=MagicMock(return_value=None))),
            patch.object(api, "password_login", AsyncMock(return_value=TOKEN_DATA)),
            patch.object(api, "get_self", AsyncMock(return_value=PROFILE)),
        ):
            response = await self.app.test_client().post(
                "/signin-kitsu", headers={"Host": "anisync.test:8443", "Origin": ORIGIN},
                json={"username": "fixture", "password": PASSWORD, "intent": "settings"},
            )
        self.assertEqual(response.status_code, 403)
        users.find_one.assert_called_once_with({
            "kitsu_user_id": PROFILE["id"], "is_guest": {"$ne": True}, "uid": "expected-user",
        })
        users.insert_one.assert_not_called()
        self.assertEqual(self.session["user"]["uid"], UID)

    async def test_password_never_reaches_logs_or_responses(self):
        for outcome in ("success", "wrong password", "malformed", "network", "unexpected"):
            with self.subTest(outcome=outcome):

                def respond(request, outcome=outcome):
                    if request.url.path.endswith("/token"):
                        fields = parse_qs(request.content.decode())
                        self.assertEqual(fields["grant_type"], ["password"])
                        self.assertEqual(fields["password"], [PASSWORD])
                        self.assertEqual(fields["username"], ["Example"])
                        self.assertEqual(request.headers["accept"], "application/json")
                        self.assertIn("application/x-www-form-urlencoded", request.headers["content-type"])
                        if outcome == "wrong password":
                            return httpx.Response(400, json={"error": "invalid_grant", "detail": PASSWORD})
                        if outcome == "malformed":
                            return httpx.Response(200, content=PASSWORD.encode())
                        if outcome == "network":
                            raise httpx.ReadTimeout(PASSWORD, request=request)
                        return httpx.Response(200, json=TOKEN_DATA)
                    self.assertEqual(request.headers["authorization"], "Bearer mock-access")
                    return httpx.Response(
                        200,
                        json={
                            "data": [
                                {
                                    "id": "55",
                                    "attributes": {"slug": "kitsu-user", "avatar": {"medium": PROFILE["avatar"]}},
                                }
                            ]
                        },
                    )

                client = PersistentAsyncClient(transport=httpx.MockTransport(respond))
                link = MagicMock(return_value=True)
                if outcome == "unexpected":
                    link.side_effect = RuntimeError(PASSWORD)
                try:
                    with (
                        patch.object(api, "get_client", return_value=client),
                        patch.object(routes, "link_kitsu", link),
                        self.assertLogs(level="DEBUG") as logs,
                    ):
                        response = await self.app.test_client().post(
                            "/connect-kitsu",
                            headers={"Host": "anisync.test:8443", "Origin": ORIGIN},
                            json={"username": " Example ", "password": PASSWORD},
                        )
                finally:
                    await client._real_close()
                content = await response.get_data(as_text=True)
                for secret in (PASSWORD, quote_plus(PASSWORD), "mock-access", "mock-refresh"):
                    self.assertNotIn(secret, content + "\n".join(logs.output))
                self.assertTrue(any("POST /connect-kitsu" in record for record in logs.output))
                self.assertFalse(any("Unhandled application error" in record for record in logs.output))
                if outcome == "success":
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(link.call_args.args[1], PROFILE)
                    self.assertNotIn("password", link.call_args.args[2])
                elif outcome == "network":
                    self.assertEqual(response.status_code, 503)
                    self.assertEqual((await response.get_json())["error"], routes.KITSU_UNAVAILABLE)
                else:
                    self.assertEqual(response.status_code, 400)
                    self.assertEqual((await response.get_json())["error"], routes.SIGN_IN_FAILED)

    async def test_both_routes_check_origin_before_grants_and_require_a_session(self):
        for path in ("/connect-kitsu", "/disconnect-kitsu"):
            for supplied in ("https://anisync.test", "http://anisync.test:8443", "null", ORIGIN + "/"):
                response = await self.app.test_client().post(path, headers={"Origin": supplied, "Referer": ORIGIN})
                self.assertEqual(response.status_code, 403)
        self.session.clear()
        for path in ("/connect-kitsu", "/disconnect-kitsu"):
            response = await self.app.test_client().post(path, headers={"Referer": ORIGIN + "/configure"})
            self.assertEqual(response.status_code, 403)

    async def test_disconnect_unlinks_locally_without_revoking_shared_token(self):
        removed = {"refresh_token": "refresh", "refresh_token_sha256": "digest"}
        order = []
        with (
            patch.object(
                routes, "unlink_kitsu", side_effect=lambda user: (order.append("unlink") or True, removed)
            ),
            patch.object(api, "revoke", AsyncMock(side_effect=lambda token: order.append("revoke"))) as revoke,
        ):
            response = await self.app.test_client().post(
                "/disconnect-kitsu",
                headers={"Host": "anisync.test:8443", "Referer": ORIGIN + "/configure"},
            )
        self.assertEqual(response.status_code, 303)
        self.assertEqual(order, ["unlink"])
        revoke.assert_not_awaited()

    async def test_account_deletion_cleans_kitsu_by_canonical_uid_and_manifest_alias(self):
        from app.routes.ui import routes as ui_routes

        user = {
            **self.user,
            "manifest_token": "install-alias",
            "mal_id": "111",
            "kitsu_user_id": "55",
            "kitsu_link_id": "link",
        }
        users = MagicMock()
        database = MagicMock()
        collections = {name: MagicMock() for name in ("kitsu_user_grants", "user_watchlist_cache")}
        database.get_collection.side_effect = lambda name: collections.get(name, MagicMock())
        with (
            patch.object(ui_routes, "owning_user", return_value=user),
            patch.object(ui_routes, "account_lock", return_value=nullcontext()),
            patch.object(ui_routes, "transfer_in_progress", return_value=False),
            patch.object(ui_routes, "account_cache_keys", return_value=[UID, "install-alias"]),
            patch.object(ui_routes, "session", {"user": {"uid": UID}}),
            patch("app.services.db.db", database),
            patch("app.services.db.users_collection", users),
            patch.object(ui_routes, "schedule_simkl_revocation"),
        ):
            async with self.app.test_request_context(
                "/delete-account",
                method="POST",
                headers={"Host": "anisync.test:8443", "Origin": ORIGIN},
            ):
                response = await ui_routes.delete_account.__wrapped__()
        self.assertEqual(response.status_code, 302)
        collections["kitsu_user_grants"].delete_one.assert_called_once_with({"_id": UID})
        collections["user_watchlist_cache"].delete_many.assert_called_once_with({"uid": {"$in": [UID, "install-alias"]}})


class TestGrantStorage(unittest.TestCase):
    def test_connect_stores_grant_separately_and_preserves_reconnect_opt_outs(self):
        users = MagicMock()
        users.update_one.return_value.matched_count = 1
        users.find_one.return_value = {"_id": UID}
        collection = MagicMock()
        collection.replace_one.return_value.matched_count = 1
        collection.find_one.return_value = None
        user = {"uid": UID, "catalogs": ["mal_watching"], "catalogs_order": ["mal_watching"]}
        fields = api.grant_fields(TOKEN_DATA)
        with (
            patch.object(kitsu_grants, "users_collection", users),
            patch.object(kitsu_grants, "grants", return_value=collection),
            patch.object(kitsu_grants, "claim_kitsu_lease", return_value="owner"),
            patch.object(kitsu_grants, "release_kitsu_lease"),
        ):
            self.assertTrue(kitsu_grants.link_kitsu(user, PROFILE, fields, None))
            grant = collection.insert_one.call_args.args[0]
            profile_fields = users.update_one.call_args.args[1]["$set"]
            self.assertEqual(grant["link_id"], profile_fields["kitsu_link_id"])
            self.assertEqual(grant["refresh_token"], TOKEN_DATA["refresh_token"])
            self.assertNotIn("refresh_token", profile_fields)
            self.assertEqual(profile_fields["catalogs"], ["mal_watching", *kitsu_grants._KITSU_DEFAULT_CATALOGS])
            user.update(profile_fields)
            user["catalogs"].remove("kitsu_dropped")
            self.assertTrue(kitsu_grants.link_kitsu(user, PROFILE, fields, grant))
            self.assertNotIn("catalogs", users.update_one.call_args.args[1]["$set"])

    def test_unlink_removes_only_the_observed_link(self):
        user = {"uid": UID, "kitsu_user_id": "55", "kitsu_link_id": "link"}
        collection = MagicMock()
        collection.find_one_and_delete.return_value = {"link_id": "link", "refresh_token": "rotated"}
        users = MagicMock()
        users.update_one.return_value.matched_count = 1
        with (
            patch.object(kitsu_grants, "grants", return_value=collection),
            patch.object(kitsu_grants, "users_collection", users),
            patch.object(kitsu_grants, "claim_kitsu_lease", return_value="owner"),
            patch.object(kitsu_grants, "release_kitsu_lease"),
        ):
            removed, grant = kitsu_grants.unlink_kitsu(user)
        self.assertTrue(removed)
        self.assertEqual(grant["refresh_token"], "rotated")
        collection.find_one_and_delete.assert_called_once_with({"_id": UID, "link_id": "link"})
        self.assertEqual(users.update_one.call_args.args[0], {"uid": UID, "kitsu_link_id": "link"})
        self.assertIn("last_sync.kitsu", users.update_one.call_args.args[1]["$unset"])

    def test_limiter_is_atomic_and_stops_after_five(self):
        collection = MagicMock()
        row = {}
        collection.find_one.side_effect = lambda _: deepcopy(row) or None

        def insert(document):
            if row:
                raise DuplicateKeyError("already inserted")
            row.update(document)

        def update(query, operation):
            if query["attempts"] != row["attempts"]:
                return SimpleNamespace(matched_count=0)
            row.update(operation["$set"])
            return SimpleNamespace(matched_count=1)

        collection.insert_one.side_effect = insert
        collection.update_one.side_effect = update
        self.assertTrue(all(routes._consume_attempt(collection, "login:digest") for _ in range(5)))
        self.assertFalse(routes._consume_attempt(collection, "login:digest"))
        self.assertEqual(len(row["attempts"]), 5)
        self.assertEqual(row["expires_at"] - row["attempts"][-1], timedelta(minutes=1))


class TestRefresh(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.user = {"uid": UID, "kitsu_user_id": "55", "kitsu_link_id": "link"}
        self.rows = {
            UID: {
                "_id": UID,
                "link_id": "link",
                **kitsu_grants.token_fields(
                    {
                        "access_token": "unchanged",
                        "refresh_token": "old-refresh",
                        "expires_at": datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=1),
                    }
                ),
            },
        }
        self.collection = MagicMock()

        def update(query, operation):
            row = self.rows.get(query["_id"])
            if not row or any(row.get(key) != value for key, value in query.items() if not isinstance(value, dict)):
                return SimpleNamespace(matched_count=0)
            row.update(operation.get("$set", {}))
            for field in operation.get("$unset", {}):
                row.pop(field, None)
            return SimpleNamespace(matched_count=1)

        self.collection.update_one.side_effect = update
        self.collection.find.side_effect = lambda query, _: [
            dict(row) for uid, row in self.rows.items() if uid != query["_id"]["$ne"]
        ]

        def current(user):
            row = self.rows.get(user["uid"])
            return dict(row) if row and row["link_id"] == user["kitsu_link_id"] else None

        def acquire(uid, _provider, **_options):
            self.rows[uid]["kitsu_refresh_lock_owner"] = "owner"
            return "owner"

        for fixture in (
            patch.object(tokens, "get_user", side_effect=lambda uid: self.user if uid == UID else None),
            patch.object(kitsu_grants, "get_kitsu_grant", side_effect=current),
            patch.object(kitsu_grants, "grants", return_value=self.collection),
            patch.object(kitsu_grants, "claim_kitsu_lease", return_value="shared-owner"),
            patch.object(kitsu_grants, "owns_kitsu_lease", return_value=True),
            patch.object(kitsu_grants, "release_kitsu_lease"),
            patch.object(kitsu_grants, "invalidate_kitsu_cache"),
            patch.object(tokens, "_acquire_refresh_lease", side_effect=acquire),
            patch.object(tokens, "_release_refresh_lease"),
        ):
            fixture.start()
            self.addCleanup(fixture.stop)

    async def test_same_access_token_rotates_revision_and_updates_shared_links(self):
        original = dict(self.rows[UID])
        self.rows["other"] = {**original, "_id": "other", "link_id": "other-link"}
        data = {**TOKEN_DATA, "access_token": original["access_token"]}
        with patch.object(api, "refresh", AsyncMock(return_value=data)) as refresh:
            result = await tokens.get_or_refresh_kitsu_token(UID)
            reused = await tokens.get_or_refresh_kitsu_token(
                UID,
                force=True,
                rejected_token=original["access_token"],
                rejected_revision=original["revision"],
            )
        refresh.assert_awaited_once_with("old-refresh")
        self.assertEqual(result, reused)
        self.assertNotEqual(result["revision"], original["revision"])
        self.assertEqual(self.rows["other"]["refresh_token"], TOKEN_DATA["refresh_token"])
        self.assertEqual(self.rows["other"]["link_id"], "other-link")

    async def test_in_flight_refresh_cannot_revive_an_unlinked_grant(self):
        reached_upstream, continue_refresh = asyncio.Event(), asyncio.Event()

        async def upstream(_):
            reached_upstream.set()
            await continue_refresh.wait()
            return TOKEN_DATA

        with patch.object(api, "refresh", side_effect=upstream):
            task = asyncio.create_task(tokens.get_or_refresh_kitsu_token(UID))
            await reached_upstream.wait()
            del self.rows[UID]
            continue_refresh.set()
            self.assertIsNone(await task)
        self.assertNotIn(UID, self.rows)

    async def test_transient_refresh_keeps_grant_and_invalid_grant_marks_expired(self):
        before = self.rows[UID]["refresh_token"]
        with patch.object(api, "refresh", AsyncMock(side_effect=api.KitsuOAuthError("http_error", 429))):
            self.assertEqual((await tokens.get_or_refresh_kitsu_token(UID))["refresh_token"], before)
        self.assertFalse(self.rows[UID].get("token_expired", False))
        with patch.object(api, "refresh", AsyncMock(side_effect=api.KitsuOAuthError("invalid_grant", 400))):
            self.assertIsNone(await tokens.get_or_refresh_kitsu_token(UID))
        self.assertTrue(self.rows[UID]["token_expired"])

    async def test_resource_401_retries_once_and_only_second_failure_strikes(self):
        old = self.rows[UID]
        new = {**old, "revision": "new-revision"}
        with (
            patch.object(kitsu_user_auth, "get_or_refresh_kitsu_token", AsyncMock(side_effect=[old, new])) as refresh,
            patch.object(kitsu_user_auth, "_strike") as strike,
        ):
            operation = AsyncMock(side_effect=api.KitsuTokenInvalidError(401))
            with self.assertRaises(api.KitsuTokenInvalidError):
                await kitsu_user_auth.call_with_kitsu_token(UID, operation, link_id="link")
        self.assertEqual(operation.await_count, 2)
        self.assertEqual(refresh.await_args.kwargs["rejected_revision"], old["revision"])
        strike.assert_called_once_with(new)


class TestServerLoginTransport(unittest.IsolatedAsyncioTestCase):
    async def test_server_refresh_falls_back_to_configured_login_using_its_own_collection(self):
        from app.services import kitsu_auth

        now = datetime.now(UTC).replace(tzinfo=None)
        collection = MagicMock()
        collection.find_one.return_value = {
            "refresh_token": "old-server-refresh",
            "expires_at": now + timedelta(hours=1),
        }
        collection.find_one_and_update.return_value = {"refresh_token": "old-server-refresh"}
        collection.update_one.return_value.matched_count = 1
        refresh_error = httpx.Response(400, json={"error": "invalid_grant"})
        password_response = httpx.Response(200, json=TOKEN_DATA)
        client = MagicMock(post=AsyncMock(side_effect=[refresh_error, password_response]))
        with (
            patch.object(kitsu_auth, "kitsu_login_enabled", return_value=True),
            patch.object(kitsu_auth, "_get_auth_col", return_value=collection),
            patch.object(kitsu_auth, "_mem_token", None),
            patch.object(kitsu_auth, "_mem_exp", None),
            patch.object(kitsu_auth, "_login_blocked_until", None),
            patch.object(kitsu_auth, "get_client", return_value=client),
            patch.object(Config, "KITSU_USERNAME", "server-account"),
            patch.object(Config, "KITSU_PASSWORD", "mock-server-password"),
        ):
            result = await kitsu_auth.get_kitsu_token()
        self.assertEqual(result, TOKEN_DATA["access_token"])
        first, second = client.post.await_args_list
        self.assertEqual(first.kwargs["data"]["refresh_token"], "old-server-refresh")
        self.assertEqual(second.kwargs["data"]["username"], "server-account")
        self.assertEqual(collection.update_one.call_args.args[0], {"_id": "auth_token"})


class TestKitsuConnectAndDisconnect(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = mongomock.MongoClient()["anisync_kitsu_fixes"]
        self.app = create_app()
        self.app.secret_key = "test-secret"
        self.user = {
            "uid": "u1",
            "mal_access_token": "mal-tok",
            "kitsu_link_id": "link-1",
            "kitsu_user_id": "777",
            "kitsu_username": "tester",
        }
        self.db.users.insert_one(dict(self.user))
        self.db.kitsu_grants.insert_one({
            "_id": "u1",
            "link_id": "link-1",
            "access_token": "acc",
            "refresh_token": "ref",
            "refresh_token_sha256": "hash-1",
        })

    def _headers(self):
        return {"Origin": "http://localhost"}

    async def test_disconnect_kitsu_never_revokes_shared_token(self):
        with (
            patch.object(kitsu_routes, "_same_origin", return_value=True),
            patch.object(kitsu_routes, "_session_user", return_value=self.user),
            patch.object(kitsu_routes, "unlink_kitsu", return_value=(True, {"refresh_token": "ref", "refresh_token_sha256": "hash-1"})),
            patch.object(kitsu_routes, "invalidate_kitsu_cache"),
            patch.object(kitsu_routes, "has_login", return_value=True),
            patch.object(kitsu_routes, "refresh_proof_after_disconnect"),
            patch.object(kitsu_api, "revoke", AsyncMock()) as revoke_mock,
        ):
            client = self.app.test_client()
            resp = await client.post("/disconnect-kitsu", headers=self._headers())
        self.assertEqual(resp.status_code, 303)
        revoke_mock.assert_not_awaited()

    async def test_connect_kitsu_upstream_errors_return_503_and_bad_creds_400(self):
        cases = [
            (kitsu_api.KitsuOAuthError("transport"), 503, kitsu_routes.KITSU_UNAVAILABLE),
            (TimeoutError("timed out"), 503, kitsu_routes.KITSU_UNAVAILABLE),
            (kitsu_api.KitsuOAuthError("http_error", 502), 503, kitsu_routes.KITSU_UNAVAILABLE),
            (kitsu_api.KitsuOAuthError("invalid_grant", 400), 400, kitsu_routes.SIGN_IN_FAILED),
        ]
        for exc, expected_status, expected_error in cases:
            with self.subTest(exc=type(exc).__name__, status=expected_status):
                with (
                    patch.object(kitsu_routes, "_same_origin", return_value=True),
                    patch.object(kitsu_routes, "_session_user", return_value=self.user),
                    patch.object(kitsu_routes, "_allowed_attempt", return_value=True),
                    patch.object(kitsu_routes, "get_kitsu_grant", return_value=None),
                    patch.object(kitsu_api, "password_login", AsyncMock(side_effect=exc)),
                ):
                    client = self.app.test_client()
                    resp = await client.post(
                        "/connect-kitsu",
                        json={"username": "user@example.com", "password": "secret"},
                        headers=self._headers(),
                    )
                self.assertEqual(resp.status_code, expected_status)
                data = await resp.get_json()
                self.assertEqual(data["error"], expected_error)

    async def test_service_account_guard_blocks_linking_service_id(self):
        token_data = {"access_token": "tok", "refresh_token": "ref", "expires_in": 3600}
        with (
            patch.object(kitsu_routes, "_same_origin", return_value=True),
            patch.object(kitsu_routes, "_session_user", return_value=self.user),
            patch.object(kitsu_routes, "_allowed_attempt", return_value=True),
            patch.object(kitsu_routes, "get_kitsu_grant", return_value=None),
            patch.object(kitsu_api, "password_login", AsyncMock(return_value=token_data)),
            patch.object(kitsu_api, "get_self", AsyncMock(return_value={"id": "999000111", "username": "svc"})),
            patch.object(kitsu_routes, "get_service_kitsu_user_id", AsyncMock(return_value="999000111")),
            patch.object(kitsu_routes, "link_kitsu") as link_mock,
        ):
            client = self.app.test_client()
            resp = await client.post(
                "/connect-kitsu",
                json={"username": "svc@example.com", "password": "secret"},
                headers=self._headers(),
            )
        self.assertEqual(resp.status_code, 403)
        data = await resp.get_json()
        self.assertEqual(data["error"], kitsu_routes.KITSU_SERVICE_ACCOUNT)
        link_mock.assert_not_called()

    async def test_service_account_guard_skips_when_service_id_unknown(self):
        with (
            patch.object(kitsu_auth, "_get_auth_col", return_value=self.db.kitsu_auth),
            patch.object(kitsu_auth, "kitsu_login_enabled", return_value=False),
        ):
            kitsu_auth._mem_service_user_id = None
            kitsu_auth._mem_service_username = None
            self.assertIsNone(await kitsu_auth.get_service_kitsu_user_id())

    async def test_expired_kitsu_card_renders_explanation_and_reconnect(self):
        async with self.app.test_request_context("/configure"):
            html = await self.app.jinja_env.get_template("configure/_accounts.html").render_async(
                user={"uid": "u1", "kitsu_username": "tester"},
                kitsu_connected=True,
                kitsu_expired=True,
                simkl_reconnect_needed=False,
                simkl_reconnect_reason=None,
                playback_owner=True,
                compare_trackers_available=False,
                url_for=lambda endpoint, **_kw: f"/{endpoint}",
            )
        self.assertIn("Kitsu signed AniSync out.", html)
        self.assertIn("Reconnect", html)
        self.assertIn("#kitsuLoginModal", html)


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
