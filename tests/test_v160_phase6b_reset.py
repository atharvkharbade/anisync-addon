import tests  # noqa: F401  isort: skip

import unittest
from contextlib import nullcontext
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock, patch

from app.services import stremio_catalog_push as push
from app.services.db import install_links as links
from app.services.db import users
from config import Config
from tests.phase6a_test_support import MemoryUsers


class ResetInstallLink(unittest.TestCase):
    def test_rotation_revokes_old_token_and_queues_only_eligible_stremio(self):
        now = datetime.now(UTC)
        original = {"uid": "12345", "manifest_token": "old_install_token", "allow_legacy_uid": True}
        collection = MemoryUsers(original)
        stremio = {"link_id": "abc", "can_manage_addons": True, "login_enabled": True}
        with (
            patch.object(links, "users_collection", collection),
            patch.object(users, "users_collection", collection),
            patch.object(links, "grants", side_effect=lambda provider: Mock(find_one=Mock(
                return_value=stremio if provider == "stremio" else {"_id": "12345"},
            ))),
            patch.object(links, "invalidate_revoked_token") as invalidate,
        ):
            token = links.rotate_install_link(original, now=now)
            self.assertIsNone(users.get_user("old_install_token", for_manifest=True))
            self.assertIsNone(users.get_user("12345", for_manifest=True))
            self.assertEqual(users.get_user(token, for_manifest=True)["uid"], "12345")
            job = collection.document[links.DELIVERY]
            self.assertEqual(job["stremio"]["status"], "pending")
            self.assertIn(links.install_key_digest("old_install_token"), job["stremio"]["predecessors"])
            self.assertEqual(job["nuvio"]["status"], "needs_reinstall")
            invalidate.assert_called_once_with("old_install_token")

    def test_rate_limit_counts_successful_rotations(self):
        now = datetime.now(UTC)
        user = {"uid": "12345", "install_link_resets": [now.replace(tzinfo=None)] * 3}
        with patch.object(links, "grants") as grants:
            with self.assertRaises(links.ResetLimit):
                links.rotate_install_link(user, now=now)
            grants.assert_not_called()


class StremioReplacement(unittest.IsolatedAsyncioTestCase):
    async def test_replaces_one_predecessor_in_place(self):
        user = {"uid": "12345", "manifest_token": "new_install_token", "enable_catalogs": False}
        grant = {"_id": "12345", "link_id": "abc", "auth_key": "provider"}
        now = datetime.now(UTC)
        job = links.pending_replacement(grant, [links.install_key_digest("old_install_token")], now)
        other = {"transportUrl": "https://elsewhere.example/manifest.json", "manifest": {"id": "other"}}
        old = {"transportUrl": "stremio://old.example/old_install_token/manifest.json", "manifest": {"id": "com.anisync.stremio"}}
        installed = [other, old, other]
        with (
            patch.multiple(Config, PROTOCOL="https", REDIRECT_URL="new.example", ADDON_LEGACY_HOSTS=("old.example",)),
            patch.object(push, "account_lock", side_effect=lambda _: nullcontext()),
            patch.object(push, "grants", return_value=Mock(find_one=Mock(return_value=grant))),
            patch.object(push, "users_collection", Mock(find_one=Mock(return_value=user))),
            patch.object(push.stremio, "addon_collection_get", AsyncMock(side_effect=[(installed, 1), (installed.copy(), 1)])),
            patch.object(push.stremio, "addon_collection_set", AsyncMock()) as replace,
        ):
            self.assertEqual(await push._replace_install(grant, user, job), "updated")
        sent = replace.await_args.args[1]
        self.assertEqual(sent[0], other)
        self.assertEqual(sent[2], other)
        self.assertEqual(sent[1]["transportUrl"], "https://new.example/new_install_token/manifest.json")

    async def test_provider_failure_keeps_new_link_active(self):
        grant = {"_id": "12345", "link_id": "abc", "auth_key": "provider"}
        now = datetime.now(UTC)
        job = links.pending_replacement(grant, [], now)
        job["attempts"] = 2
        user = {"uid": "12345", "manifest_token": "new_install_token", links.DELIVERY: {"stremio": job}}
        collection = Mock()
        with (
            patch.object(push, "grants", return_value=Mock(find_one=Mock(return_value=grant))),
            patch.object(push, "users_collection", collection),
            patch.object(push, "_replace_install", AsyncMock(side_effect=TimeoutError)),
        ):
            self.assertTrue(await push._run_replacement(user, now))
        fields = collection.update_one.call_args.args[1]["$set"]
        self.assertEqual(fields[links.STREMIO_REPLACEMENT]["status"], "failed")
        self.assertNotIn("manifest_token", fields)
