import tests  # noqa: F401  isort: skip

import unittest
from copy import deepcopy
from unittest.mock import AsyncMock, MagicMock, patch

from app.api import stremio as stremio_api
from app.factory import create_app
from app.routes.auth import anilist as al_routes
from app.routes.auth import kitsu as kitsu_routes
from app.routes.auth import mal as mal_routes
from app.routes.auth import playback as pb_routes
from app.routes.auth import simkl as simkl_routes
from app.routes.auth import stremio as stremio_routes
from app.routes.auth.access import PROOF
from app.routes.utils import _rate_limit_buckets
from app.services.db import kitsu_grants, playback_grants
from config import Config


class TestDisconnectNeedsPost(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()

    def setUp(self):
        _rate_limit_buckets.clear()

    # ----------------------------------------------------------------------
    # 1. CLAIM 1: DISCONNECT & LOGOUT CSRF / GET CONFIRMATION
    # ----------------------------------------------------------------------
    async def test_disconnect_mal_unconfirmed_get_blocked(self):
        client = self.app.test_client()
        fake_user = {"uid": "user_test_mal", "mal_access_token": "valid_token"}
        with patch("app.routes.auth.mal.session", {"user": {"uid": "user_test_mal"}}), \
             patch("app.routes.auth.mal.owning_user", return_value=fake_user), \
             patch("app.routes.auth.mal.save_tracker_connection") as mock_store:
            resp = await client.get("/disconnect-mal")
            self.assertEqual(resp.status_code, 302)
            self.assertEqual(resp.headers["Location"], "/configure#accounts")
            mock_store.assert_not_called()

    async def test_disconnect_mal_get_never_disconnects_post_does(self):
        client = self.app.test_client()
        fake_user = {"uid": "user_test_mal", "mal_access_token": "valid_token"}
        # A GET, even with the old confirm parameter, never disconnects
        with patch("app.routes.auth.mal.session", {"user": {"uid": "user_test_mal"}}), \
             patch("app.routes.auth.mal.owning_user", return_value=fake_user), \
             patch("app.routes.auth.mal.save_tracker_connection") as mock_store:
            resp = await client.get("/disconnect-mal?confirm=1")
            self.assertEqual(resp.status_code, 302)
            mock_store.assert_not_called()

        # POST
        fake_user2 = {"uid": "user_test_mal", "mal_access_token": "valid_token"}
        from config import Config

        same_origin = {"Host": Config.REDIRECT_URL, "Origin": f"{Config.PROTOCOL}://{Config.REDIRECT_URL}"}
        with patch("app.routes.auth.mal.session", {"user": {"uid": "user_test_mal"}}), \
             patch("app.routes.auth.mal.owning_user", return_value=fake_user2), \
             patch("app.routes.auth.mal.save_tracker_connection") as mock_store:
            resp = await client.post("/disconnect-mal", headers=same_origin)
            self.assertEqual(resp.status_code, 302)
            mock_store.assert_called()

    async def test_disconnect_anilist_unconfirmed_get_blocked(self):
        client = self.app.test_client()
        fake_user = {"uid": "user_test_al", "anilist_token": "valid_token"}
        with patch("app.routes.auth.anilist.session", {"user": {"uid": "user_test_al"}}), \
             patch("app.routes.auth.anilist.owning_user", return_value=fake_user), \
             patch("app.routes.auth.anilist.save_tracker_connection") as mock_store:
            resp = await client.get("/disconnect-anilist")
            self.assertEqual(resp.status_code, 302)
            self.assertEqual(resp.headers["Location"], "/configure#accounts")
            mock_store.assert_not_called()

    async def test_disconnect_simkl_unconfirmed_get_blocked(self):
        client = self.app.test_client()
        fake_user = {"uid": "user_test_simkl", "simkl_access_token": "valid_token"}
        with patch("app.routes.auth.simkl.session", {"user": {"uid": "user_test_simkl"}}), \
             patch("app.routes.auth.simkl.owning_user", return_value=fake_user), \
             patch("app.routes.auth.simkl.save_tracker_connection") as mock_store:
            resp = await client.get("/disconnect-simkl")
            self.assertEqual(resp.status_code, 302)
            self.assertEqual(resp.headers["Location"], "/configure#accounts")
            mock_store.assert_not_called()

    async def test_logout_unconfirmed_get_does_not_clear_session(self):
        client = self.app.test_client()
        mock_session = MagicMock()
        with patch("app.routes.auth.session.session", mock_session):
            resp = await client.get("/logout")
            self.assertEqual(resp.status_code, 302)
            self.assertEqual(resp.headers["Location"], "/")
            mock_session.clear.assert_not_called()

        with patch("app.routes.auth.session.session", mock_session):
            resp = await client.post("/logout")
            self.assertEqual(resp.status_code, 302)
            mock_session.clear.assert_called()



class _Col:
    def __init__(self, docs=None):
        self.docs = list(docs or [])

    @staticmethod
    def _matches(doc: dict, q: dict) -> bool:
        return all(doc.get(k) == v for k, v in q.items())

    def find_one(self, q: dict, projection=None):
        return next((deepcopy(d) for d in self.docs if self._matches(d, q)), None)

    def update_one(self, q: dict, update: dict, upsert: bool = False):
        idx = next((i for i, d in enumerate(self.docs) if self._matches(d, q)), None)
        if idx is not None:
            for k, v in (update.get("$set") or {}).items():
                self.docs[idx][k] = deepcopy(v)
        elif upsert:
            doc = dict(q)
            doc.update(deepcopy(update.get("$setOnInsert") or {}))
            doc.update(deepcopy(update.get("$set") or {}))
            self.docs.append(doc)


class _MemDB:
    def __init__(self):
        self.users = _Col()
        self.playback_login_authority = _Col()
        self.nuvio_user_grants = _Col()
        self.stremio_user_grants = _Col()
        self.kitsu_user_grants = _Col()

    def get_collection(self, name: str):
        return getattr(self, name)


class DisconnectProofFallbackTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.app = create_app()
        self.db = _MemDB()

    def _patch_db(self):
        return (
            patch.object(playback_grants, "db", self.db),
            patch.object(playback_grants, "users_collection", self.db.users),
            patch.object(kitsu_grants, "db", self.db),
            patch.object(kitsu_grants, "users_collection", self.db.users),
            patch.object(kitsu_grants, "grants", return_value=self.db.kitsu_user_grants),
        )

    def test_finish_signin_keeps_existing_valid_proof_when_linking_playback(self):
        uid = "u1"
        user = {"uid": uid, "mal_id": "101", "mal_access_token": "mal-tok"}
        self.db.users.docs = [user]
        self.db.playback_login_authority.docs = [{"_id": uid, "ids": {"mal": "101"}}]
        sess = {"user": {"uid": uid}, PROOF: {"uid": uid, "provider": "mal", "identity": "101"}}

        patches = self._patch_db()
        with patches[0], patches[1], patches[2], patches[3], patches[4], patch.object(pb_routes, "session", sess):
            pb_routes.finish_signin("nuvio", "nuvio-id", uid, False, True)
            self.assertEqual(sess[PROOF], {"uid": uid, "provider": "mal", "identity": "101"})

            # Fresh sign-in (created=True or empty PROOF) still binds Nuvio proof
            fresh_sess = {}
            with patch.object(pb_routes, "session", fresh_sess):
                pb_routes.finish_signin("nuvio", "nuvio-id", uid, True, True)
                self.assertEqual(fresh_sess[PROOF], {"uid": uid, "provider": "nuvio", "identity": "nuvio-id"})

    def test_after_disconnect_falls_back_from_deleted_nuvio_or_stremio(self):
        uid = "u2"
        user = {
            "uid": uid,
            "mal_id": "101",
            "mal_access_token": "mal-tok",
            "anilist_id": "202",
            "anilist_token": "al-tok",
        }
        self.db.users.docs = [user]
        self.db.playback_login_authority.docs = [{"_id": uid, "ids": {"mal": "101", "anilist": "202"}}]
        sess = {"user": {"uid": uid}, PROOF: {"uid": uid, "provider": "nuvio", "identity": "gone-nuvio"}}

        patches = self._patch_db()
        with patches[0], patches[1], patches[2], patches[3], patches[4], patch.object(pb_routes, "session", sess):
            still = pb_routes.after_disconnect(uid)
            self.assertTrue(still)
            self.assertEqual(sess[PROOF]["provider"], "mal")
            self.assertTrue(playback_grants.owns_account(user, sess[PROOF]))

    def test_after_disconnect_logs_out_when_no_connected_providers_remain(self):
        uid = "u3"
        user = {"uid": uid, "mal_id": "101"}  # token already removed
        self.db.users.docs = [user]
        self.db.playback_login_authority.docs = [{"_id": uid, "ids": {"mal": "101"}}]
        sess = {"user": {"uid": uid}, PROOF: {"uid": uid, "provider": "nuvio", "identity": "gone"}}

        patches = self._patch_db()
        with patches[0], patches[1], patches[2], patches[3], patches[4], patch.object(pb_routes, "session", sess):
            still = pb_routes.after_disconnect(uid)
            self.assertFalse(still)
            self.assertNotIn("user", sess)
            self.assertNotIn(PROOF, sess)

    def test_unpinned_tracker_is_never_promoted_as_fallback_proof(self):
        uid = "u4"
        user = {"uid": uid, "mal_id": "999", "mal_access_token": "spoof-or-legacy"}
        self.db.users.docs = [user]
        self.db.playback_login_authority.docs = [{"_id": uid, "ids": {}}]  # mal not pinned!
        patches = self._patch_db()
        with patches[0], patches[1], patches[2], patches[3], patches[4]:
            self.assertIsNone(playback_grants.fallback_proof(user))

    async def test_tracker_and_kitsu_disconnect_routes_keep_settings_owned(self):
        uid = "u5"
        user = {
            "uid": uid,
            "mal_id": "101",
            "mal_access_token": "mal-tok",
            "anilist_id": "202",
            "anilist_token": "al-tok",
            "simkl_id": "303",
            "simkl_access_token": "simkl-tok",
            "kitsu_user_id": "404",
            "kitsu_link_id": "k-link",
        }
        self.db.users.docs = [dict(user)]
        self.db.playback_login_authority.docs = [{"_id": uid, "ids": {"mal": "101", "anilist": "202", "simkl": "303"}}]
        self.db.kitsu_user_grants.docs = [{"_id": uid, "link_id": "k-link", "refresh_token_sha256": "abc", "refresh_token": "rt"}]
        self.db.stremio_user_grants.docs = [{"_id": uid, "identity": "stremio-id", "login_enabled": True}]

        patches = self._patch_db()
        with patches[0], patches[1], patches[2], patches[3], patches[4]:
            # 1. Holding AniList proof, disconnect AniList -> shifts proof cleanly, owns_account stays True
            sess = {"user": {"uid": uid}, PROOF: {"uid": uid, "provider": "anilist", "identity": "202"}}
            al_user = dict(user)
            same_origin = {"Host": Config.REDIRECT_URL, "Origin": f"{Config.PROTOCOL}://{Config.REDIRECT_URL}"}
            async with self.app.test_request_context("/disconnect-anilist", method="POST", headers=same_origin):
                with (
                    patch.object(al_routes, "session", sess),
                    patch.object(al_routes, "owning_user", return_value=al_user),
                    patch.object(al_routes, "save_tracker_connection", return_value=True),
                    patch.object(al_routes, "invalidate_user_watchlist_cache"),
                    patch.object(al_routes, "get_kitsu_grant", return_value=self.db.kitsu_user_grants.docs[0]),
                    patch.object(al_routes, "has_login", return_value=True),
                ):
                    await al_routes.disconnect_anilist.__wrapped__()
            self.assertEqual(sess["user"]["uid"], uid)
            self.assertNotEqual(sess[PROOF]["provider"], "anilist")
            self.assertTrue(playback_grants.owns_account(al_user, sess[PROOF]))

            # 2. Holding Kitsu proof, disconnect Kitsu -> strips Kitsu before fallback, shifts proof to MAL/Simkl/Stremio
            sess_k = {"user": {"uid": uid}, PROOF: {"uid": uid, "provider": "kitsu", "identity": "404"}}
            k_user = dict(user)
            async with self.app.test_request_context(
                "/disconnect-kitsu",
                method="POST",
                headers={"Host": Config.REDIRECT_URL, "Origin": f"https://{Config.REDIRECT_URL}"},
            ):
                with (
                    patch.object(Config, "PROTOCOL", "https"),
                    patch.object(kitsu_routes, "session", sess_k),
                    patch.object(kitsu_routes, "owning_user", return_value=k_user),
                    patch.object(
                        kitsu_routes,
                        "unlink_kitsu",
                        side_effect=lambda u: (self.db.kitsu_user_grants.docs.clear() or True, None),
                    ),
                    patch.object(kitsu_routes, "invalidate_kitsu_cache"),
                    patch.object(kitsu_routes, "has_login", return_value=True),
                ):
                    await kitsu_routes.disconnect_kitsu()
            self.assertNotEqual(sess_k[PROOF]["provider"], "kitsu")
            k_user_after = {k: v for k, v in k_user.items() if k not in kitsu_grants.KITSU_USER_FIELDS}
            self.assertTrue(playback_grants.owns_account(k_user_after, sess_k[PROOF]))

            # 3. Holding MAL proof, disconnect MAL -> shifts proof to Simkl/Stremio
            sess_m = {"user": {"uid": uid}, PROOF: {"uid": uid, "provider": "mal", "identity": "101"}}
            mal_user = dict(user)
            async with self.app.test_request_context("/disconnect-mal", method="POST", headers=same_origin):
                with (
                    patch.object(mal_routes, "session", sess_m),
                    patch.object(mal_routes, "owning_user", return_value=mal_user),
                    patch.object(mal_routes, "save_tracker_connection", return_value=True),
                    patch.object(mal_routes, "invalidate_user_watchlist_cache"),
                    patch.object(mal_routes, "get_kitsu_grant", return_value=None),
                    patch.object(mal_routes, "has_login", return_value=True),
                ):
                    await mal_routes.disconnect_mal.__wrapped__()
            self.assertNotEqual(sess_m[PROOF]["provider"], "mal")
            self.assertTrue(playback_grants.owns_account(mal_user, sess_m[PROOF]))

            # 4. Holding Simkl proof, disconnect Simkl -> shifts proof cleanly
            sess_s = {"user": {"uid": uid}, PROOF: {"uid": uid, "provider": "simkl", "identity": "303"}}
            sim_user = dict(user)
            async with self.app.test_request_context("/disconnect-simkl", method="POST", headers=same_origin):
                with (
                    patch.object(simkl_routes, "session", sess_s),
                    patch.object(simkl_routes, "owning_user", return_value=sim_user),
                    patch.object(simkl_routes, "save_tracker_connection", return_value=True),
                    patch.object(simkl_routes, "schedule_simkl_revocation"),
                    patch.object(simkl_routes, "clear_simkl_membership"),
                    patch.object(simkl_routes, "invalidate_user_watchlist_cache"),
                    patch.object(simkl_routes, "get_kitsu_grant", return_value=None),
                    patch.object(simkl_routes, "has_login", return_value=True),
                ):
                    await simkl_routes.disconnect_simkl.__wrapped__()
            self.assertNotEqual(sess_s[PROOF]["provider"], "simkl")
            self.assertTrue(playback_grants.owns_account(sim_user, sess_s[PROOF]))

    async def test_stremio_profile_conflict_preserves_attempt_for_retry(self):
        pending = {
            "auth_key": "root-key",
            "account_id": "root",
            "local_key": True,
            "profiles": [
                {"id": "master", "name": "Master Profile", "has_pin": False, "primary": True, "can_manage_addons": True},
                {"id": "second", "name": "Anime", "has_pin": False, "primary": False, "can_manage_addons": True},
            ],
        }
        collection = MagicMock()
        collection.find_one.return_value = pending
        collection.find_one_and_delete.return_value = pending
        sess = {"stremio_attempt_binding": "browser"}
        headers = {"Origin": "https://anisync.test", "Host": "anisync.test"}

        with (
            patch.object(Config, "REDIRECT_URL", "anisync.test"),
            patch.object(Config, "PROTOCOL", "https"),
            patch.object(stremio_routes, "session", sess),
            patch.object(pb_routes, "session", sess),
            patch.object(stremio_routes, "limit_attempt", return_value=True),
            patch.object(stremio_routes.db, "get_collection", return_value=collection),
            patch.object(stremio_routes, "claim_write_lease", return_value="worker"),
            patch.object(stremio_routes, "release_write_lease"),
            patch.object(
                stremio_routes,
                "bind",
                side_effect=[playback_grants.LinkConflict(), ("user-1", True, True)],
            ),
            patch.object(stremio_routes, "request_push"),
            patch.object(stremio_routes, "refresh_recommendations"),
            patch.object(stremio_api, "authenticate_profile", AsyncMock(return_value="scoped-key")),
            patch.object(
                stremio_api,
                "get_user",
                AsyncMock(side_effect=[{"_id": "root"}, {"parent_id": "root", "_id": "second"}]),
            ),
        ):
            client = self.app.test_client()
            conflict = await client.post(
                "/connect-stremio/profile",
                headers=headers,
                json={"attempt": "one-use", "profile_id": "master", "pin": ""},
            )
            self.assertEqual(conflict.status_code, 409)
            self.assertIn("stremio_attempt_binding", sess)
            collection.find_one_and_delete.assert_not_called()

            # User can immediately choose another profile without 403
            ok = await client.post(
                "/connect-stremio/profile",
                headers=headers,
                json={"attempt": "one-use", "profile_id": "second", "pin": ""},
            )
            self.assertEqual(ok.status_code, 200)
            collection.find_one_and_delete.assert_called_once()
            self.assertNotIn("stremio_attempt_binding", sess)
