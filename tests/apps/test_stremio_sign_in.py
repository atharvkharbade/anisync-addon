import tests  # noqa: F401  isort: skip

import json
import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx

from app.api import stremio
from app.factory import create_app
from app.routes.auth import helpers
from app.routes.auth import stremio as routes
from app.services import stremio_renewal, watched_push
from app.services.db import playback_grants as state
from app.services.stremio_credentials import stored_profile_pin, stremio_email, stremio_key
from config import Config


class GrantOwnership(unittest.TestCase):
    def setUp(self):
        self.user = {"uid": "existing", "mal_id": "19", "mal_access_token": "tracker"}
        self.collection = MagicMock()
        self.collection.find_one.return_value = None
        self.collection.replace_one.return_value.matched_count = 1
        self.authority = MagicMock()
        self.authority.find_one.return_value = {"ids": {"mal": "19"}}
        self.proof = {"uid": "existing", "provider": "mal", "identity": "19"}
        for name, mock in (
            ("grants", MagicMock(return_value=self.collection)),
            ("exact_user", MagicMock(return_value=self.user)),
            ("account_lock", MagicMock(side_effect=lambda _uid: nullcontext())),
            ("_invalidate_history", MagicMock()),
            ("db", MagicMock(get_collection=MagicMock(return_value=self.authority))),
        ):
            p = patch.object(state, name, mock)
            p.start()
            self.addCleanup(p.stop)

    def test_new_manifest_only_bind_is_refused(self):
        with self.assertRaises(state.LinkConflict):
            state.bind("stremio", "hash", {"auth_key": "key"}, "existing", None)
        self.collection.insert_one.assert_not_called()
        self.assertEqual(state.bind("stremio", "hash", {"auth_key": "new"}, "existing", self.proof), ("existing", False, True))
        self.assertTrue(self.collection.insert_one.call_args.args[0]["login_enabled"])

    def test_login_identity_cannot_be_unlinked_or_rotated_from_manifest_origin(self):
        grant = {"_id": "existing", "identity": "hash", "link_id": "first", "login_enabled": True}
        self.collection.find_one.return_value = grant
        with self.assertRaises(state.LinkConflict):
            state.unlink("stremio", "existing", None)
        with self.assertRaises(state.LinkConflict):
            state.bind("stremio", "hash", {}, "existing", None)
        self.collection.find_one_and_delete.return_value = grant
        self.assertEqual(state.unlink("stremio", "existing", self.proof), grant)
        state._invalidate_history.assert_called_once_with("existing", "stremio", grant, discard=True)

    def test_proof_checks_pinned_identity_and_uid(self):
        self.assertTrue(state.owns_account(self.user, self.proof))
        self.assertFalse(state.owns_account(self.user | {"mal_id": "20"}, self.proof | {"identity": "20"}))
        self.assertFalse(state.owns_account(self.user, self.proof | {"uid": "other"}))

    def test_new_account_has_independent_install_token(self):
        digest = state.identity_digest("account", "primary")
        uid = f"stremio_{digest[:40]}"
        state.exact_user.side_effect = [None, None, {"uid": uid}]
        with patch.object(state, "users_collection") as users, \
                patch.object(state, "transfer_in_progress", return_value=False):
            self.assertEqual(state.bind("stremio", digest, {}, None, None), (uid, True, True))
        user = users.update_one.call_args.args[1]["$setOnInsert"]
        self.assertFalse(user["allow_legacy_uid"])
        self.assertNotEqual(user["manifest_token"], uid)

    def test_tracker_attempt_cannot_link_without_ownership(self):
        current = {"user": {"uid": "existing"}, "playback_auth": {"uid": "existing", "provider": "manifest"}}
        with patch.object(helpers, "owning_user", return_value=None):
            with self.assertRaises(helpers.TrackerSignInRequired):
                helpers.start_tracker_attempt(current, "mal", "link")
        self.assertEqual(current["playback_auth"]["provider"], "manifest")


class StremioRoutes(unittest.IsolatedAsyncioTestCase):
    async def test_profile_finish_rejects_another_scope_and_consumes_only_successful_choice(self):
        app = create_app()
        pending = {
            "auth_key": "root-key", "account_id": "root", "local_key": True,
            "profiles": [{"id": "child", "name": "Child", "has_pin": True, "primary": False, "can_manage_addons": True}],
        }
        collection = MagicMock()
        collection.find_one.return_value = pending
        collection.find_one_and_delete.return_value = pending
        session = {"stremio_attempt_binding": "browser"}
        headers = {"Origin": "https://anisync.test", "Host": "anisync.test"}
        with (
            patch.object(Config, "REDIRECT_URL", "anisync.test"),
            patch.object(Config, "PROTOCOL", "https"),
            patch.object(routes, "session", session),
            patch("app.routes.auth.playback.session", session),
            patch.object(routes, "limit_attempt", return_value=True),
            patch.object(routes.db, "get_collection", return_value=collection),
            patch.object(routes, "claim_write_lease", return_value="worker"),
            patch.object(routes, "release_write_lease"),
            patch.object(routes, "bind", return_value=("user-1", True, True)) as bind,
            patch.object(routes, "request_push"),
            patch.object(routes, "refresh_recommendations"),
            patch.object(stremio, "authenticate_profile", AsyncMock(return_value="scoped-key")) as scoped,
            patch.object(stremio, "get_user", AsyncMock(side_effect=[
                {"parent_id": "other", "_id": "child"}, {"parent_id": "root", "_id": "child"},
            ])),
        ):
            client = app.test_client()
            data = {"attempt": "one-use", "profile_id": "child", "pin": "1234"}
            denied = await client.post("/connect-stremio/profile", headers=headers, json=data)
            self.assertEqual(denied.status_code, 400)
            collection.find_one_and_delete.assert_not_called()
            accepted = await client.post("/connect-stremio/profile", headers=headers, json=data)
        self.assertEqual(accepted.status_code, 200)
        scoped.assert_awaited_with("root-key", "child", "1234")
        collection.find_one_and_delete.assert_called_once()
        fields = bind.call_args.args[2]
        self.assertNotIn("auth_key", fields)
        self.assertEqual(stremio_key(fields), "scoped-key")
        self.assertEqual(stored_profile_pin(fields), "1234")
        self.assertNotIn("pin", fields)
        self.assertNotIn("stremio_attempt_binding", session)

    async def test_origin_and_profile_challenge_never_return_key(self):
        app = create_app()
        session = {}
        user = {"_id": "account", "email": "private@example.com", "premiumPrefs": {
            "userProfiles": {
                "main": {"name": "Main", "isMaster": True},
                "kid": {"name": "Kid", "hasPin": True, "canManageAddons": False},
            },
        }}
        collection = MagicMock()
        headers = {"Origin": "https://anisync.test", "Host": "anisync.test"}
        with (
            patch.object(Config, "REDIRECT_URL", "anisync.test"),
            patch.object(Config, "PROTOCOL", "https"),
            patch.object(routes, "session", session),
            patch("app.routes.auth.playback.session", session),
            patch.object(routes, "limit_attempt", return_value=True),
            patch.object(routes.db, "get_collection", return_value=collection),
            patch.object(stremio, "login", new_callable=AsyncMock, return_value="private-key"),
            patch.object(stremio, "get_user", new_callable=AsyncMock, return_value=user),
        ):
            client = app.test_client()
            denied = await client.post("/connect-stremio", headers=headers | {"Origin": "https://other.test"}, json={})
            opened = await client.post("/connect-stremio", headers=headers, json={
                "email": "private@example.com", "password": "private-password",
            })
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(opened.status_code, 202)
        result = await opened.get_json()
        self.assertEqual(result["profiles"][1], {"id": "kid", "name": "Kid", "has_pin": True})
        self.assertNotIn("private", await opened.get_data(as_text=True))
        document = collection.insert_one.call_args.args[0]
        self.assertNotIn("private-key", str(document))
        self.assertNotIn("private@example.com", str(document))
        self.assertEqual((stremio_key(document), stremio_email(document)), ("private-key", "private@example.com"))
        self.assertNotIn("password", document)
        self.assertNotEqual(document["_id"], result["attempt"])

    async def test_callback_profiles_require_the_original_browser_and_expose_no_credentials(self):
        app = create_app()
        browser = {"stremio_attempt_binding": "browser"}
        profiles = [{"id": "kid", "name": "Kid", "has_pin": True, "primary": False}]
        collection = MagicMock()
        collection.find_one.side_effect = lambda where, _projection: (
            {"auth_key": "private-key", "profiles": profiles}
            if where["_id"] == state.identity_digest("challenge")
            and where["binding"] == "browser" and where["target_uid"] is None
            else None
        )
        headers = {"Origin": "https://anisync.test", "Host": "anisync.test"}
        with (
            patch.object(Config, "REDIRECT_URL", "anisync.test"),
            patch.object(Config, "PROTOCOL", "https"),
            patch.object(routes, "session", browser),
            patch("app.routes.auth.playback.session", browser),
            patch.object(routes.db, "get_collection", return_value=collection),
        ):
            client = app.test_client()
            result = await client.post("/connect-stremio/profiles", headers=headers, json={"attempt": "challenge"})
            self.assertEqual(result.status_code, 200)
            self.assertEqual(await result.get_json(), {
                "ok": True, "profiles": [{"id": "kid", "name": "Kid", "has_pin": True}],
            })
            browser["stremio_attempt_binding"] = "another-browser"
            denied = await client.post("/connect-stremio/profiles", headers=headers, json={"attempt": "challenge"})
            self.assertEqual(denied.status_code, 404)
            browser.clear()
            missing = await client.post("/connect-stremio/profiles", headers=headers, json={"attempt": "challenge"})
            self.assertEqual(missing.status_code, 403)
        collection.find_one_and_delete.assert_not_called()

    async def test_single_usable_profile_connects_with_root_key_even_when_its_id_differs(self):
        app = create_app()
        user = {"_id": "account", "premiumPrefs": {"userProfiles": {
            "invalid": None, "different-profile-id": {"name": "Main", "hasPin": False},
        }}}
        with (
            patch.object(Config, "REDIRECT_URL", "anisync.test"),
            patch.object(Config, "PROTOCOL", "https"),
            patch.object(routes, "limit_attempt", return_value=True),
            patch.object(routes, "bind", return_value=("regular-user", True, True)) as bind,
            patch.object(routes, "request_push"),
            patch.object(routes, "refresh_recommendations"),
            patch.object(stremio, "get_user", new_callable=AsyncMock, return_value=user),
        ):
            response = await app.test_client().post("/connect-stremio", headers={
                "Origin": "https://anisync.test", "Host": "anisync.test",
            }, json={"auth_key": "root-key"})
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("profiles", await response.get_json())
        fields = bind.call_args.args[2]
        self.assertEqual(bind.call_args.args[1], state.identity_digest("account", "primary"))
        self.assertEqual(fields["profile_name"], "Main")
        self.assertTrue(fields["can_manage_addons"])

    async def test_verified_http_200_rejections_are_typed(self):
        def upstream(request):
            if request.url.path == "/api/login":
                return httpx.Response(200, json={"code": 3, "message": "Wrong passphrase", "wrongPass": True})
            code = 1 if request.url.path == "/api/getUser" else 40
            return httpx.Response(200, json={"error": {"code": code, "message": "Session does not exist"}})

        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
            with patch.object(stremio, "get_client", return_value=client):
                with self.assertRaises(stremio.SignInRejected):
                    await stremio.login("email@example.com", "bad")
                with self.assertRaises(stremio.InvalidKey):
                    await stremio.get_user("expired")
                with self.assertRaises(stremio.InvalidKey):
                    await stremio.logout("expired")

    async def test_profile_api_fallback_and_definitive_invalid_key(self):
        seen = []

        def upstream(request):
            data = json.loads(request.content)
            seen.append((request.url.path, data))
            if data["type"] == "AuthenticateProfile":
                return httpx.Response(200, json={"result": {"verified": True}})
            if data["type"] == "SetProfile":
                return httpx.Response(200, json={"result": {"user": {"auth_key": "scoped"}}})
            return httpx.Response(200, json={"error": {"message": "Invalid auth key"}})

        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
            with patch.object(stremio, "get_client", return_value=client):
                self.assertEqual(await stremio.authenticate_profile("root", "kid", "1234"), "scoped")
                with self.assertRaises(stremio.InvalidKey):
                    await stremio.get_user("expired")
        self.assertEqual(seen[0][1], {"type": "AuthenticateProfile", "authKey": "root", "profileId": "kid", "pin": "1234"})
        self.assertNotIn("pin", seen[1][1])

    async def test_datastore_and_addon_contracts(self):
        requests = []

        async def post(url, **kwargs):
            request = kwargs["json"]
            requests.append(request)
            if url.endswith("datastoreGet"):
                return httpx.Response(200, json={"result": [{"_id": "kitsu:1"}]})
            if url.endswith("addonCollectionGet"):
                return httpx.Response(200, json={"result": {"addons": [], "lastModified": 123}})
            return httpx.Response(200, json={"result": {"success": False}})

        with patch.object(stremio, "get_client", return_value=SimpleNamespace(post=post)):
            self.assertEqual(await stremio.datastore_get_library("key"), [{"_id": "kitsu:1"}])
            self.assertEqual(await stremio.addon_collection_get("key"), stremio.AddonCollection([], 123))
            with self.assertRaises(stremio.StremioError):
                await stremio.addon_collection_set("key", [])
        self.assertEqual(requests[0], {"authKey": "key", "collection": "libraryItem", "all": True})
        self.assertEqual(requests[1], {"type": "AddonCollectionGet", "authKey": "key", "update": False})

    async def test_credential_encryption_and_auto_renewal(self):
        from app.services.crypto import decrypt_credential, encrypt_credential
        from app.services.stremio_renewal import renew_stremio_session

        secret_pwd = "my-super-secret-password-123!"
        encrypted = encrypt_credential(secret_pwd)
        self.assertNotEqual(encrypted, secret_pwd)
        self.assertEqual(decrypt_credential(encrypted), secret_pwd)

        grant = {
            "_id": "user-123",
            "link_id": "link-123",
            "email": "user@example.com",
            "encrypted_password": encrypted,
            "auth_key": "old-expired-key",
            "account_id": "acct-1",
            "profile_id": None,
        }
        mock_grants_col = MagicMock()
        with (
            patch("app.services.stremio_renewal.stremio.login", new_callable=AsyncMock, return_value="fresh-renewed-key"),
            patch("app.services.stremio_renewal.grants", return_value=mock_grants_col),
            patch("app.services.stremio_renewal.stremio.get_user", new_callable=AsyncMock, return_value={}),
            patch("app.services.stremio_renewal.stremio.account_identity", return_value=("acct-1", None)),
        ):
            new_key = await renew_stremio_session(grant)
            self.assertEqual(new_key, "fresh-renewed-key")
            self.assertNotIn("auth_key", grant)
            self.assertEqual(stremio_key(grant), "fresh-renewed-key")
            self.assertFalse(grant["expired"])
            mock_grants_col.update_one.assert_called_once()


class TestStremioRenewal(unittest.IsolatedAsyncioTestCase):

    async def test_stremio_renewal_distinguishes_timeout_from_rejected_signin(self):
        grant = {
            "_id": "stremio_1",
            "link_id": "l1",
            "account_id": "acc1",
            "auth_key": "old-key",
            "email": "u@example.com",
            "encrypted_password": "enc",
            "watched_consent": True,
        }
        with (
            patch.object(stremio_renewal, "decrypt_credential", return_value="pw"),
            patch.object(stremio_renewal.stremio, "login", AsyncMock(side_effect=httpx.ConnectTimeout("timeout"))),
        ):
            with self.assertRaises(stremio_renewal.RenewalUnavailable):
                await stremio_renewal.renew_stremio_session(grant)

        with (
            patch.object(stremio_renewal, "decrypt_credential", return_value="pw"),
            patch.object(stremio_renewal.stremio, "login", AsyncMock(side_effect=stremio.SignInRejected("bad"))),
        ):
            self.assertIsNone(await stremio_renewal.renew_stremio_session(grant))

        # watched_push keeps grant alive with retry=True on RenewalUnavailable, and expires on None
        async def _check_push(renewal_side_effect, expected_retry, expected_expire_calls):
            result_holder = []

            def capture_finish(_provider, _grant, _mode, res, _status):
                result_holder.append(res)

            with (
                patch.object(watched_push, "grants") as grants_fn,
                patch.object(watched_push, "renew_write_lease", return_value=True),
                patch.object(watched_push, "_sync", AsyncMock(side_effect=stremio.InvalidKey())),
                patch.object(watched_push, "_finish", side_effect=capture_finish),
                patch.object(watched_push, "expire") as expire_mock,
                patch.object(stremio_renewal, "renew_stremio_session", AsyncMock(side_effect=renewal_side_effect)),
            ):
                grants_fn.return_value.find_one.return_value = grant
                grants_fn.return_value.update_one.return_value = MagicMock(matched_count=1)
                await watched_push._run_claimed("stremio_1", "stremio", "k", "owner")
                self.assertEqual(result_holder[0].retry, expected_retry)
                self.assertEqual(expire_mock.call_count, expected_expire_calls)

        await _check_push(stremio_renewal.RenewalUnavailable("timeout"), True, 0)
        await _check_push([None], False, 1)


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
