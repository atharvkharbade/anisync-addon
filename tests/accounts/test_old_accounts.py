import tests  # noqa: F401  isort: skip

import secrets
import unittest
from contextlib import nullcontext
from datetime import UTC, date, datetime
from unittest.mock import Mock, patch

from app.factory import create_app
from app.routes import events, install_access
from app.routes.auth.helpers import resolve_or_create_user
from app.routes.install_access import NOTICE_CATALOG, NOTICE_ID, InstallAccess
from app.services.db import install_links as links
from app.services.db import users
from app.services.db.connection import users_collection
from config import Config
from tests.support.config_page import MemoryUsers


class TestPrefixedAccountSignIn(unittest.TestCase):
    """Prefixed legacy accounts (al_/simkl_) keep their exact uid and data when the tracker signs in."""

    def setUp(self):
        self.num = str(900000000 + secrets.randbelow(99999999))
        self.uids = [f"simkl_{self.num}", f"al_{self.num}", self.num]

    def tearDown(self):
        users_collection.delete_many({"uid": {"$in": self.uids}})

    def _sign_in(self, provider):
        session = {}
        with resolve_or_create_user(session, {"target_uid": None, "intent": "signin"}, provider, self.num) as (uid, user):
            pass
        return session, uid, user

    def test_prefixed_simkl_account_keeps_exact_uid_and_data(self):
        legacy = f"simkl_{self.num}"
        users_collection.insert_one({"uid": legacy, "simkl_id": self.num, "simkl_access_token": "tok", "hide_nsfw": False})
        session, uid, user = self._sign_in("simkl")
        self.assertEqual(uid, legacy)
        self.assertEqual(session["user"]["uid"], legacy)
        doc = users_collection.find_one({"uid": legacy})
        self.assertEqual((doc["simkl_access_token"], doc["hide_nsfw"]), ("tok", False))
        self.assertEqual(user["simkl_access_token"], "tok")
        self.assertIsNone(users_collection.find_one({"uid": self.num}))

    def test_prefixed_anilist_account_keeps_exact_uid(self):
        legacy = f"al_{self.num}"
        users_collection.insert_one({"uid": legacy, "anilist_id": self.num, "anilist_token": "tok"})
        _, uid, _ = self._sign_in("anilist")
        self.assertEqual(uid, legacy)
        self.assertEqual(users_collection.count_documents({"uid": {"$in": self.uids}}), 1)


class LegacyResolution(unittest.TestCase):
    def test_lookup_order_and_cutoff(self):
        row = {"uid": "12345", "manifest_token": "al_install_token", "allow_legacy_uid": True}
        db = MemoryUsers(row)
        with (
            patch.object(users, "users_collection", db),
            patch.object(Config, "LEGACY_UID_CUTOFF", date(2000, 1, 1)),
            patch.object(install_access, "_observe_legacy_uid") as observe,
            patch.object(install_access.db, "get_collection", return_value=Mock(find_one=Mock(return_value=None))),
        ):
            token = install_access.resolve_install("al_install_token")
            self.assertFalse(token.legacy)
            self.assertFalse(token.notice_only)
            for alias in ("12345", "al_12345", "simkl_12345"):
                access = install_access.resolve_install(alias)
                self.assertTrue(access.legacy)
                self.assertTrue(access.notice_only)
            self.assertEqual(observe.call_count, 3)
            db.document["allow_legacy_uid"] = False
            self.assertIsNone(install_access.resolve_install("12345"))
            self.assertIsNone(install_access.resolve_install("simkl_12345"))
            self.assertIsNone(install_access.resolve_install("guest_missing"))
            self.assertEqual(db.writes, [])

    def test_observation_has_no_raw_uid_and_logs_at_most_once(self):
        collection = Mock()
        collection.update_one.side_effect = [Mock(upserted_id="first"), Mock(upserted_id=None)]
        now = datetime(2026, 11, 21, tzinfo=UTC)
        with (
            patch.object(install_access.db, "get_collection", return_value=collection),
            patch.object(install_access.logger, "info") as message,
        ):
            install_access._observe_legacy_uid("12345", now)
            install_access._observe_legacy_uid("12345", now)
        message.assert_called_once()
        first, second = collection.update_one.call_args_list
        self.assertEqual(first.args[0], second.args[0])
        self.assertNotIn("12345", str(first.args))

    def test_cutoff_acknowledges_events_without_tracking(self):
        event = Mock(credential="12345", resource="player")
        with (
            patch.object(events, "resolve_install", return_value=InstallAccess({"uid": "12345"}, True, True)),
            patch.object(events, "timeout", side_effect=lambda _: nullcontext()),
            patch.object(events, "accept_player") as write,
        ):
            self.assertEqual(events._accept(event), ([], None))
            write.assert_not_called()


class NoticeRoutes(unittest.IsolatedAsyncioTestCase):
    async def test_notice_resources_and_empty_media_at_cutoff(self):
        user = {"uid": "12345", "enable_discovery_catalogs": False, "enable_catalogs": False}
        lookup = (user, "uid")
        with (
            patch.object(install_access, "lookup_user_key", return_value=lookup),
            patch.object(install_access, "_observe_legacy_uid"),
            patch.object(Config, "LEGACY_UID_CUTOFF", date(2000, 1, 1)),
        ):
            client = create_app().test_client()
            manifest = await (await client.get("/12345/manifest.json")).get_json()
            self.assertEqual(manifest["catalogs"], [NOTICE_CATALOG])
            self.assertEqual(manifest["resources"], ["catalog", "meta"])
            catalog = await (await client.get("/12345/catalog/series/anisync_reinstall.json")).get_json()
            self.assertEqual([row["id"] for row in catalog["metas"]], [NOTICE_ID])
            meta = await (await client.get(f"/12345/meta/series/{NOTICE_ID}.json")).get_json()
            self.assertEqual(meta["meta"]["videos"], [])
            self.assertTrue(meta["meta"]["links"][0]["url"].endswith("/configure"))
            missing = await (await client.get("/12345/meta/series/kitsu:12.json")).get_json()
            self.assertEqual(missing, {"meta": {}})
            subtitles = await (await client.get("/12345/subtitles/series/kitsu:12:1.json")).get_json()
            self.assertEqual(subtitles, {"subtitles": []})


class LegacyMigration(unittest.TestCase):
    def test_tokenless_account_gets_a_token_without_breaking_uid_access(self):
        user = {"uid": "12345"}
        grant = {"link_id": "grant"}
        collection = MemoryUsers(user)
        with (
            patch.object(links, "account_lock", side_effect=lambda _: nullcontext()),
            patch.object(links, "exact_user", side_effect=lambda _: collection.document.copy()),
            patch.object(links, "uid_install_keys", return_value=["12345", "al_12345"]),
            patch.object(links, "grants", return_value=Mock(find_one=Mock(return_value=grant))),
            patch.object(links, "users_collection", collection),
        ):
            prepared = links.prepare_legacy_migration("12345", datetime.now(UTC))
        self.assertTrue(prepared["manifest_token"])
        self.assertTrue(prepared["allow_legacy_uid"])
        job = prepared[links.LEGACY_MIGRATION]["stremio"]
        self.assertEqual(job["status"], "pending")
        self.assertIn(links.install_key_digest("al_12345"), job["predecessors"])
