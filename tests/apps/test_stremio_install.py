import tests  # noqa: F401  isort: skip

import unittest
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import mongomock
from quart import render_template_string

from app.api import stremio
from app.api import stremio as stremio_api
from app.factory import create_app
from app.routes.auth import stremio as stremio_routes
from app.routes.manifest.builder import MANIFEST
from app.services import stremio_catalog_push
from app.services import stremio_catalog_push as push_svc
from app.services.db import install_links as links
from config import Config

USER = {"uid": "u1", "manifest_token": "tok1", "is_guest": False}
GRANT = {"_id": "u1", "link_id": "l1", "auth_key": "k1", "can_manage_addons": True, "profile_name": "Master"}


class TestStremioDirectInstall(unittest.IsolatedAsyncioTestCase):
    async def test_install_to_collection_handles_new_existing_update_and_permission(self):
        no_perm = await push_svc.install_to_collection("u1", USER, {**GRANT, "can_manage_addons": False})
        self.assertEqual(no_perm, "no_permission")

        desired_manifest = push_svc.build_user_manifest("u1", USER, schedule_recommendations=False)
        dest = push_svc.manifest_url(USER)
        other_addon = {"transportUrl": "https://other.test/manifest.json", "manifest": {"id": "other.addon"}}
        grants_col = Mock()

        with (
            patch.object(push_svc, "claim_write_lease", return_value="lease1"),
            patch.object(push_svc, "release_write_lease"),
            patch.object(push_svc, "exact_user", return_value=USER),
            patch.object(push_svc, "grants", return_value=grants_col),
            patch.object(stremio_api, "addon_collection_get", AsyncMock(return_value=([other_addon], 10))),
            patch.object(stremio_api, "addon_collection_set", AsyncMock()) as setter,
        ):
            grants_col.find_one.return_value = {"_id": "u1"}
            res = await push_svc.install_to_collection("u1", USER, GRANT)
        self.assertEqual(res, "installed")
        sent = setter.await_args.args[1]
        self.assertEqual(len(sent), 2)
        # Nothing in the list takes over AniSync's shows, so it goes last.
        self.assertEqual(sent[1]["transportUrl"], dest)

        matching = {"transportUrl": dest, "manifest": desired_manifest}
        stale = {"transportUrl": f"stremio://{Config.REDIRECT_URL}/tok1/manifest.json", "manifest": {"id": desired_manifest["id"], "catalogs": []}}
        for original in [matching, stale]:
            with (
                self.subTest(original=original),
                patch.object(push_svc, "claim_write_lease", return_value="lease1"),
                patch.object(push_svc, "release_write_lease"),
                patch.object(push_svc, "exact_user", return_value=USER),
                patch.object(push_svc, "grants", return_value=grants_col),
                patch.object(stremio_api, "addon_collection_get", AsyncMock(side_effect=[
                    ([original], 11), ([original], 11), ([], 12), ([matching], 13),
                ])),
                patch.object(stremio_api, "addon_collection_set", AsyncMock()) as setter,
            ):
                outcome = await push_svc.install_to_collection("u1", USER, GRANT)
                self.assertEqual(outcome, "reinstalled")
                self.assertEqual([c.args[1] for c in setter.await_args_list], [[], [matching]])

    async def test_restore_original_without_overwriting_concurrent_addons(self):
        original = {"transportUrl": push_svc.manifest_url(USER), "manifest": {"id": push_svc.MANIFEST["id"]}}
        other = {"manifest": {"id": "other"}}
        with (
            patch.object(stremio_api, "addon_collection_get", AsyncMock(side_effect=[
                ([], 2), ([other], 3), ([original, other], 4),
            ])),
            patch.object(stremio_api, "addon_collection_set", AsyncMock(side_effect=[
                None, stremio_api.StremioError(), None,
            ])) as setter,
        ):
            outcome = await push_svc._reinstall("key", USER, [original], [0], {})
        self.assertEqual(outcome, "restored")
        self.assertEqual(setter.await_args.args[1], [original, other])

    async def test_lost_response_does_not_duplicate_reinstalled_addon(self):
        desired = {"id": push_svc.MANIFEST["id"], "catalogs": [], "resources": []}
        original = {"transportUrl": push_svc.manifest_url(USER), "manifest": desired}
        with (
            patch.object(stremio_api, "addon_collection_get", AsyncMock(side_effect=[([], 2), ([original], 3)])),
            patch.object(stremio_api, "addon_collection_set", AsyncMock(side_effect=[None, TimeoutError()])) as write,
        ):
            outcome = await push_svc._reinstall("key", USER, [original], [0], desired)
        self.assertEqual(outcome, "reinstalled")
        self.assertEqual(write.await_count, 2)

    async def test_install_route_checks_auth_permission_and_returns_profile(self):
        app = create_app()
        headers = {"Origin": "https://anisync.test", "Host": "anisync.test"}
        col = Mock()
        col.find_one.side_effect = [
            None,
            {**GRANT, "can_manage_addons": False},
            GRANT,
        ]
        with (
            patch.object(Config, "PROTOCOL", "https"),
            patch.object(Config, "REDIRECT_URL", "anisync.test"),
            patch.object(stremio_routes, "target_uid", return_value="u1"),
            patch.object(stremio_routes, "limit_attempt", return_value=True),
            patch.object(stremio_routes, "exact_user", return_value=USER),
            patch.object(stremio_routes, "grants", return_value=col),
            patch.object(stremio_routes, "install_to_collection", AsyncMock(return_value="installed")),
        ):
            async with app.test_request_context("/stremio/install", method="POST", headers=headers, json={}):
                missing = await stremio_routes.install_stremio()
            async with app.test_request_context("/stremio/install", method="POST", headers=headers, json={}):
                no_perm = await stremio_routes.install_stremio()
            async with app.test_request_context("/stremio/install", method="POST", headers=headers, json={}):
                ok = await stremio_routes.install_stremio()
        self.assertEqual(missing[1], 409)
        self.assertEqual(no_perm[0]["result"], "no_permission")
        self.assertFalse(no_perm[0]["ok"])
        self.assertTrue(ok[0]["ok"])
        self.assertEqual(ok[0]["result"], "installed")
        self.assertEqual(ok[0]["profile"], "Master")

    async def test_install_template_renders_all_four_states_cleanly(self):
        app = create_app()
        tpl = "{% include 'configure/_install.html' %}"
        base = {
            "user": USER,
            "playback_owner": True,
            "nuvio_config": {"base": "https://nuvio.test", "key": "k"},
            "manifest_url": "https://anisync.test/tok1/manifest.json",
            "manifest_magnet": "stremio://anisync.test/tok1/manifest.json",
            "install_reset_csrf": "csrf",
            "install_reset_label": "Reset my install link",
            "install_delivery": None,
            "install_delivery_labels": {},
        }
        stremio_g = {"profile_name": "Master Profile", "expired": False, "can_manage_addons": True}
        nuvio_g = {"profile_name": "Default", "expired": False}

        async with app.test_request_context("/configure"):
            both = await render_template_string(tpl, **base, playback_grants={"stremio": stremio_g, "nuvio": nuvio_g})
            only_s = await render_template_string(tpl, **base, playback_grants={"stremio": stremio_g})
            only_n = await render_template_string(tpl, **base, playback_grants={"nuvio": nuvio_g})
            none = await render_template_string(tpl, **base, playback_grants={})

        for name, html in [("both", both), ("only_s", only_s), ("only_n", only_n), ("none", none)]:
            with self.subTest(state=name):
                self.assertIn('id="direct_install_btn"', html)
                self.assertIn('id="stremio-web-install"', html)
                self.assertIn('id="manifest_url"', html)
                self.assertIn("data-copy-install", html)

        self.assertIn('id="stremio-install-btn"', both)
        self.assertIn('id="nuvio-install-dialog"', both)
        self.assertIn("as-install-card--hero", only_s)
        self.assertIn("Also use Nuvio?", only_s)
        self.assertNotIn('id="nuvio-install-dialog"', only_s)
        self.assertIn("as-install-card--hero", only_n)
        self.assertIn("Also use Stremio?", only_n)
        self.assertIn('id="nuvio-install-dialog"', only_n)
        self.assertNotIn('id="stremio-install-btn"', only_n)
        self.assertIn("Copy for Nuvio", none)


class InstallDeliverySettled(unittest.TestCase):
    def setUp(self):
        self.users = mongomock.MongoClient().db.users

    def test_direct_install_clears_reinstall_notice(self):
        self.users.insert_one({"uid": "1", links.DELIVERY: {
            "stremio": {"status": "pending", "job_id": "j", "due_at": 1, "attempts": 2},
            "nuvio": {"status": "needs_reinstall"},
        }})
        with patch.object(links, "users_collection", self.users):
            links.mark_install_delivered("1", "stremio")
            links.mark_install_delivered("1", "nuvio")
        delivery = self.users.find_one({"uid": "1"})[links.DELIVERY]
        self.assertEqual(delivery["stremio"], {"status": "updated"})
        self.assertEqual(delivery["nuvio"], {"status": "updated"})

    def test_install_without_a_reset_adds_nothing(self):
        self.users.insert_one({"uid": "2"})
        with patch.object(links, "users_collection", self.users):
            links.mark_install_delivered("2", "stremio")
        self.assertNotIn(links.DELIVERY, self.users.find_one({"uid": "2"}))

    def test_not_connected_stays(self):
        self.users.insert_one({"uid": "3", links.DELIVERY: {"nuvio": {"status": "not_connected"}}})
        with patch.object(links, "users_collection", self.users):
            links.mark_install_delivered("3", "nuvio")
        self.assertEqual(self.users.find_one({"uid": "3"})[links.DELIVERY]["nuvio"]["status"], "not_connected")


class TestReplaceOldInstall(unittest.IsolatedAsyncioTestCase):

    async def test_install_replaces_legacy_uid_entry_and_ignores_foreign_entries(self):
        user = {
            "uid": "2000002",
            "manifest_token": "tok-secret-123",
            "allow_legacy_uid": False,
            "catalogs": ["anisync_trending"],
            "catalogs_order": ["anisync_trending"],
        }
        grant = {"_id": "2000002", "auth_key": "k-1", "link_id": "link-1", "can_manage_addons": True}
        addons = [
            {
                "transportUrl": f"{Config.PROTOCOL}://{Config.REDIRECT_URL}/other-user/manifest.json",
                "manifest": {"id": MANIFEST["id"], "catalogs": []},
            },
            {
                "transportUrl": f"{Config.PROTOCOL}://{Config.REDIRECT_URL}/2000002/manifest.json",
                "manifest": {"id": MANIFEST["id"], "catalogs": []},
            },
        ]
        pushed = []

        async def fake_set(_key, new_addons):
            pushed.append(list(new_addons))
            addons[:] = new_addons

        fake_grant_col = MagicMock()
        with (
            patch.object(stremio_catalog_push, "exact_user", return_value=user),
            patch.object(stremio_catalog_push, "grants", return_value=fake_grant_col),
            patch.object(stremio_catalog_push, "claim_write_lease", return_value="owner-1"),
            patch.object(stremio_catalog_push, "release_write_lease"),
            patch.object(stremio_catalog_push.stremio, "addon_collection_get", AsyncMock(side_effect=lambda _: stremio.AddonCollection(list(addons), "m1"))),
            patch.object(stremio_catalog_push.stremio, "addon_collection_set", AsyncMock(side_effect=fake_set)),
        ):
            fake_grant_col.find_one.return_value = grant
            outcome = await stremio_catalog_push.install_to_collection("2000002", user, grant)

        self.assertEqual(outcome, "reinstalled")
        self.assertEqual(len(pushed), 2)
        self.assertEqual(pushed[0], pushed[1][:1])
        result_urls = [a["transportUrl"] for a in pushed[1]]
        self.assertEqual(
            result_urls,
            [
                f"{Config.PROTOCOL}://{Config.REDIRECT_URL}/other-user/manifest.json",
                f"{Config.PROTOCOL}://{Config.REDIRECT_URL}/tok-secret-123/manifest.json",
            ],
        )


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
