import tests  # noqa: F401  isort: skip

import asyncio
import unittest
from contextlib import ExitStack, nullcontext
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock, patch

import httpx
import mongomock
from quart import Blueprint, Quart

from app.api import anilist as anilist_api
from app.api import jikan as jikan_api
from app.api import kitsu as kitsu_api
from app.api import nuvio as nuvio_api
from app.api import stremio as stremio_api
from app.lib.log import describe_logging_policy, redact
from app.routes.auth import helpers as auth_helpers
from app.routes.auth import kitsu as kitsu_route
from app.routes.auth import tracker_claims, tracker_transfers
from app.routes.auth.blueprint import auth_bp
from app.routes.catalog import recommendations as rec_route
from app.routes.catalog.discovery import handler as discovery_handler
from app.routes.catalog.sorting.content_filters import excluded_by_user
from app.services import (
    kitsu_auth,
    nuvio_user_auth,
    nuvio_watched_push,
    show_details,
    watched_push,
)
from app.services import db as root_db
from app.services.db import kitsu_grants, playback_grants, users as db_users, write_leases
from app.services.watched_titles import PushResult, WatchedTitle
from config import Config


def _make_auth_app() -> Quart:
    app = Quart(__name__)
    app.secret_key = "test-secret"
    ui = Blueprint("ui", __name__)
    ui.add_url_rule("/configure", endpoint="configure", view_func=lambda: "settings")
    ui.add_url_rule("/", endpoint="index", view_func=lambda: "home")
    app.register_blueprint(ui)
    app.register_blueprint(auth_bp)
    return app


class TestA1KitsuDeleteCurrentLease(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = mongomock.MongoClient()["anisync_a1"]
        self.users = self.db.get_collection("users")
        self.app = _make_auth_app()
        self.owner_uid = "owner_a1"
        self.other_uid = "other_a1"
        self.users.insert_one({
            "_id": self.other_uid,
            "uid": self.other_uid,
            "kitsu_user_id": "555",
            "kitsu_link_id": "link-other",
            "manifest_token": "tok-other",
        })
        self.users.insert_one({
            "_id": self.owner_uid,
            "uid": self.owner_uid,
            "anilist_id": "al-owner",
            "anilist_token": "tok-al-owner",
            "manifest_token": "tok-owner",
        })
        self.db.get_collection("kitsu_user_grants").insert_one({
            "_id": self.other_uid,
            "link_id": "link-other",
            **kitsu_grants.token_fields(kitsu_api.grant_fields({
                "access_token": "tok-kitsu-old",
                "refresh_token": "ref-old",
                "expires_in": 3600,
            })),
        })
        self.db.get_collection(playback_grants.AUTHORITY).insert_one({
            "_id": self.owner_uid,
            "ids": {"anilist": "al-owner"},
        })

    async def _post_delete_current(self, leased_targets: list, fail_for_uid: str | None = None):
        def fake_claim(key, owner=None, ttl=None):
            leased_targets.append(key)
            if fail_for_uid and key == f"link:{fail_for_uid}":
                return None
            return f"lease-{key}"

        with ExitStack() as stack:
            for mod in (root_db, db_users, auth_helpers, tracker_claims, tracker_transfers, playback_grants, kitsu_grants, write_leases):
                if hasattr(mod, "db"):
                    stack.enter_context(patch.object(mod, "db", self.db))
            for mod in (db_users, playback_grants, kitsu_grants):
                if hasattr(mod, "users_collection"):
                    stack.enter_context(patch.object(mod, "users_collection", self.users))
            stack.enter_context(patch.object(tracker_transfers, "account_lock", side_effect=lambda *a, **k: nullcontext()))
            stack.enter_context(patch.object(tracker_transfers, "claim_kitsu_lease", side_effect=fake_claim))
            stack.enter_context(patch.object(tracker_transfers, "release_kitsu_lease"))
            stack.enter_context(patch.object(kitsu_grants, "claim_kitsu_lease", side_effect=fake_claim))
            stack.enter_context(patch.object(kitsu_grants, "release_kitsu_lease"))
            stack.enter_context(patch.object(tracker_transfers, "schedule_simkl_revocation"))
            stack.enter_context(patch.object(tracker_claims, "schedule_simkl_revocation"))
            stack.enter_context(patch.object(tracker_claims, "request_push"))
            stack.enter_context(patch.object(tracker_claims, "refresh_recommendations"))
            stack.enter_context(patch.object(tracker_claims, "owning_user", return_value=self.users.find_one({"uid": self.owner_uid})))

            owner = self.users.find_one({"uid": self.owner_uid})
            other = self.users.find_one({"uid": self.other_uid})
            client = self.app.test_client()
            async with client.session_transaction() as sess:
                sess["user_id"] = self.owner_uid
                sess["playback_auth"] = {"uid": self.owner_uid, "provider": "anilist", "identity": "al-owner"}
                auth_helpers.store_tracker_claim(
                    sess,
                    auth_helpers.TrackerLinkCollision(other, owner),
                    "kitsu",
                    "555",
                    {
                        "profile": {"id": "555", "username": "kuser", "avatar": ""},
                        "fields": kitsu_api.grant_fields({
                            "access_token": "tok-kitsu-new",
                            "refresh_token": "ref-new",
                            "expires_in": 3600,
                        }),
                    },
                )
                claim_id = sess[auth_helpers.CLAIM_SESSION_KEY]
                self.claim_id = claim_id
                csrf = tracker_claims._csrf(sess, claim_id, "delete-current")
                claim = self.db.get_collection(auth_helpers.CLAIMS).find_one({"_id": claim_id})
                confirmation = tracker_claims._plan(claim, other, owner, sess)["confirmation"]

            return await client.post(
                "/tracker-account-choice",
                form={
                    "claim_id": self.claim_id,
                    "choice": "delete-current",
                    "csrf_token": csrf,
                    "confirmation": confirmation,
                },
            )

    async def test_kitsu_delete_current_claims_both_leases(self):
        leased = []
        resp = await self._post_delete_current(leased)
        self.assertEqual(resp.status_code, 303)
        self.assertIn("#install", resp.headers["Location"])
        self.assertIn(f"link:{self.owner_uid}", leased)
        self.assertIn(f"link:{self.other_uid}", leased)

    async def test_kitsu_delete_current_fails_when_other_lease_held(self):
        leased = []
        resp = await self._post_delete_current(leased, fail_for_uid=self.other_uid)
        self.assertEqual(resp.status_code, 303)
        self.assertIn("#accounts", resp.headers["Location"])
        # Transfer did not run: claim is still present and owner still exists.
        self.assertIsNotNone(self.db.get_collection(auth_helpers.CLAIMS).find_one({"_id": self.claim_id}))
        self.assertIsNotNone(self.users.find_one({"uid": self.owner_uid}))


class TestA2KitsuIdentityLock(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = mongomock.MongoClient()["anisync_a2"]
        self.users = self.db.get_collection("users")
        self.app = _make_auth_app()
        self.uid = "user_a2"
        self.users.insert_one({"_id": self.uid, "uid": self.uid, "manifest_token": "tok-a2"})
        self.origin = f"{Config.PROTOCOL}://{Config.REDIRECT_URL}"

    async def test_connect_and_signin_kitsu_conflict_when_transfer_holds_identity_lock(self):
        kitsu_id = "777"
        lock_key = tracker_transfers.tracker_identity_key("kitsu", kitsu_id)

        with ExitStack() as stack:
            for mod in (root_db, playback_grants, kitsu_grants, write_leases):
                if hasattr(mod, "db"):
                    stack.enter_context(patch.object(mod, "db", self.db))
            for mod in (playback_grants, kitsu_grants):
                if hasattr(mod, "users_collection"):
                    stack.enter_context(patch.object(mod, "users_collection", self.users))
            stack.enter_context(patch.object(
                kitsu_api,
                "password_login",
                AsyncMock(return_value={"access_token": "tok", "refresh_token": "ref", "expires_in": 3600}),
            ))
            stack.enter_context(patch.object(kitsu_api, "get_self", AsyncMock(return_value={"id": kitsu_id, "username": "kuser"})))
            stack.enter_context(patch.object(kitsu_route, "_session_user", return_value=self.users.find_one({"uid": self.uid})))

            # Hold the exact Kitsu identity lock used by transfers.
            with playback_grants.account_lock(lock_key):
                client = self.app.test_client()
                resp_connect = await client.post(
                    "/connect-kitsu",
                    json={"username": "u@example.com", "password": "secret-password"},
                    headers={"Host": Config.REDIRECT_URL, "Origin": self.origin},
                )
                self.assertEqual(resp_connect.status_code, 409)

                resp_signin = await client.post(
                    "/signin-kitsu",
                    json={"username": "u@example.com", "password": "secret-password"},
                    headers={"Host": Config.REDIRECT_URL, "Origin": self.origin},
                )
                self.assertEqual(resp_signin.status_code, 409)


class TestA3LogRedaction(unittest.TestCase):
    def test_prefixed_secrets_redacted_in_plain_json_and_urlencoded(self):
        names = (
            "mal_access_token",
            "simkl_access_token",
            "gemini_api_key",
            "deepseek_api_key",
            "rpdb_api_key",
            "profile_pin",
            "encrypted_password",
            "code_verifier",
            "anilist_token",
        )
        secret = "SuperSecretValue123"
        for name in names:
            with self.subTest(name=name):
                plain = redact(f"{name}={secret} ok=1")
                self.assertNotIn(secret, plain)
                self.assertIn("[redacted]", plain)

                as_json = redact(f'{{"{name}": "{secret}", "ok": true}}')
                self.assertNotIn(secret, as_json)
                self.assertIn("[redacted]", as_json)

                as_escaped_json = redact(f'{{\\"{name}\\": \\"{secret}\\"}}')
                self.assertNotIn(secret, as_escaped_json)

                as_url = redact(f"https://example.com/cb%3f{name}%3d{secret}")
                self.assertNotIn(secret, as_url)
                self.assertIn("[redacted]", as_url)

                as_url_json = redact(f"%22{name}%22%3a%22{secret}%22")
                self.assertNotIn(secret, as_url_json)

    def test_bare_key_redacted_only_in_query_string(self):
        secret = "ApiKeySecret99"
        for sample in (
            f"https://api.example.com/v1?key={secret}&page=1",
            f"https://api.example.com/v1?page=1&key={secret}",
            f"https://api.example.com/v1%3fkey%3d{secret}",
            f"https://api.example.com/v1%3fpage%3d1%26key%3d{secret}",
        ):
            with self.subTest(sample=sample):
                out = redact(sample)
                self.assertNotIn(secret, out)
                self.assertIn("[redacted]", out)

        policy = describe_logging_policy()
        self.assertIn("API keys in query strings", policy["redaction"])

    def test_non_secrets_stay_unchanged(self):
        for line in (
            "monkey=1",
            "keyword=isekai",
            "tokenizer ready",
            "pinned=true",
            "cache key=abc",
            '{"key": "abc"}',
        ):
            with self.subTest(line=line):
                self.assertEqual(redact(line), line)


class TestA4KitsuAuthRejectedToken(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = mongomock.MongoClient()["anisync_a4"]
        kitsu_auth._mem_token = None
        kitsu_auth._mem_exp = None
        kitsu_auth._login_blocked_until = None

    def tearDown(self):
        kitsu_auth._mem_token = None
        kitsu_auth._mem_exp = None
        kitsu_auth._login_blocked_until = None

    async def test_force_refresh_skips_rejected_token_and_returns_new_token(self):
        col = self.db.get_collection("kitsu_auth")
        future = datetime.now(UTC).replace(tzinfo=None) + timedelta(days=20)
        col.insert_one({
            "_id": "auth_token",
            "access_token": "rejected-tok",
            "refresh_token": "ref-1",
            "expires_at": future,
            "refresh_lock_until": 9e12,
        })

        sleeps = 0

        async def fake_sleep(_delay):
            nonlocal sleeps
            sleeps += 1
            if sleeps == 2:
                # Another worker finishes refreshing and writes a new token mid-wait.
                col.update_one(
                    {"_id": "auth_token"},
                    {"$set": {"access_token": "fresh-tok", "expires_at": future}},
                )

        with (
            patch.object(kitsu_auth, "kitsu_login_enabled", return_value=True),
            patch.object(kitsu_auth, "_get_auth_col", return_value=col),
            patch.object(kitsu_auth.asyncio, "sleep", side_effect=fake_sleep),
            patch.object(kitsu_api, "refresh", AsyncMock()) as refresh_mock,
        ):
            token = await kitsu_auth.get_kitsu_token(force_refresh=True, rejected_token="rejected-tok")

        self.assertEqual(token, "fresh-tok")
        self.assertEqual(sleeps, 2)
        refresh_mock.assert_not_awaited()

    async def test_kitsu_authed_get_passes_rejected_token_on_401(self):
        resp_401 = httpx.Response(401, request=httpx.Request("GET", "https://kitsu.io/api/edge/anime"))
        resp_200 = httpx.Response(200, request=httpx.Request("GET", "https://kitsu.io/api/edge/anime"))
        fake_client = Mock()
        fake_client.get = AsyncMock(side_effect=[resp_401, resp_200])

        with (
            patch.object(kitsu_auth, "kitsu_login_enabled", return_value=True),
            patch.object(kitsu_auth, "get_kitsu_token", AsyncMock(side_effect=["old-tok", "new-tok"])) as get_tok,
            patch.object(kitsu_auth, "get_client", return_value=fake_client),
        ):
            resp = await kitsu_auth.kitsu_authed_get("https://kitsu.io/api/edge/anime")

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            get_tok.await_args_list[1].kwargs,
            {"force_refresh": True, "rejected_token": "old-tok"},
        )


class TestA5NuvioUnsafeRow(unittest.IsolatedAsyncioTestCase):
    async def test_negative_season_skips_show_x_and_syncs_show_y(self):
        grant = {"account_id": "acc-1", "profile_id": "prof-1", "profile_index": 1}
        profile = nuvio_api.Profile("prof-1", 1, "Main", True, False)
        show_x = WatchedTitle("10", "series", 2, 12, "Show X")
        show_y = WatchedTitle("20", "series", 2, 12, "Show Y")
        rows = [
            {"id": "r1", "user_id": "acc-1", "profile_id": 1, "content_id": "kitsu:10", "content_type": "series", "season": -1, "episode": 1},
            {"id": "r2", "user_id": "acc-1", "profile_id": 1, "content_id": "kitsu:20", "content_type": "series", "season": 1, "episode": 1},
        ]
        uploaded = []

        async def fake_push(_token, _idx, batch):
            uploaded.extend(row.copy() for row in batch)

        checkpoint = Mock()
        result = PushResult()
        with (
            patch.object(nuvio_user_auth, "access_token", AsyncMock(return_value="tok")),
            patch.object(nuvio_api, "profiles", AsyncMock(return_value=[profile])),
            patch.object(nuvio_api, "watched_cursor", AsyncMock(return_value=1)),
            patch.object(nuvio_api, "watched_page", AsyncMock(return_value=rows)),
            patch.object(nuvio_api, "push_watched", AsyncMock(side_effect=fake_push)),
        ):
            await nuvio_watched_push.push(
                grant, [(show_x, 0), (show_y, 0)], before_write=Mock(), checkpoint=checkpoint, result=result,
            )

        self.assertFalse(result.partial)
        self.assertFalse(result.retry)
        self.assertEqual([r["content_id"] for r in uploaded], ["kitsu:20"])
        self.assertEqual([r["episode"] for r in uploaded], [2])
        checkpoint.assert_called_once_with({"20": 2})
        self.assertEqual([item["id"] for item in result.skipped_items], ["10"])

    async def test_mismatched_user_or_profile_still_returns_none(self):
        grant = {"account_id": "acc-1", "profile_id": "prof-1", "profile_index": 1}
        profile = nuvio_api.Profile("prof-1", 1, "Main", True, False)
        show_y = WatchedTitle("20", "series", 2, 12, "Show Y")

        for bad_row in (
            {"id": "r1", "user_id": "other-acc", "profile_id": 1, "content_id": "kitsu:20", "content_type": "series", "season": 1, "episode": 1},
            {"id": "r1", "user_id": "acc-1", "profile_id": 99, "content_id": "kitsu:20", "content_type": "series", "season": 1, "episode": 1},
        ):
            with self.subTest(bad_row=bad_row):
                with (
                    patch.object(nuvio_api, "profiles", AsyncMock(return_value=[profile])),
                    patch.object(nuvio_api, "watched_cursor", AsyncMock(return_value=1)),
                    patch.object(nuvio_api, "watched_page", AsyncMock(return_value=[bad_row])),
                ):
                    snap = await nuvio_watched_push._read_watched(lambda op: op("tok"), grant, {show_y.content_id: show_y.kind})
                self.assertIsNone(snap)


class TestA6ShowDetailsTemporaryFailures(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = mongomock.MongoClient()["anisync_a6"]
        self.cache = self.db.get_collection("show_details_cache")

    async def test_anilist_timeout_and_5xx_not_cached_but_null_media_cached(self):
        req = httpx.Request("POST", "https://graphql.anilist.co")
        err_500 = httpx.HTTPStatusError("err", request=req, response=httpx.Response(500, request=req))
        with (
            patch.object(root_db, "db", self.db),
            patch.object(anilist_api, "_gql", AsyncMock(side_effect=[httpx.ReadTimeout("timeout"), err_500, {"data": {"Media": None}}])) as gql,
        ):
            res1 = await show_details.get_show_details(101)
            self.assertTrue(res1.get("degraded"))
            self.assertIsNone(self.cache.find_one({"key": "al:101"}))

            res2 = await show_details.get_show_details(101)
            self.assertTrue(res2.get("degraded"))
            self.assertIsNone(self.cache.find_one({"key": "al:101"}))

            res3 = await show_details.get_show_details(101)
            self.assertNotIn("degraded", res3)
            self.assertIsNotNone(self.cache.find_one({"key": "al:101"}))
            self.assertEqual(gql.await_count, 3)

    async def test_kitsu_cast_5xx_and_timeout_not_cached_but_404_cached(self):
        req = httpx.Request("GET", "https://kitsu.io/api/edge/castings")
        fake_client = Mock()
        fake_client.get = AsyncMock(side_effect=[
            httpx.ReadTimeout("timeout"),
            httpx.Response(503, request=req),
            httpx.Response(404, request=req),
        ])
        with (
            patch.object(root_db, "db", self.db),
            patch.object(show_details, "get_client", return_value=fake_client),
        ):
            r1 = await show_details.get_kitsu_cast("202")
            self.assertTrue(r1.get("degraded"))
            self.assertIsNone(self.cache.find_one({"key": "kitsu:202"}))

            r2 = await show_details.get_kitsu_cast("202")
            self.assertTrue(r2.get("degraded"))
            self.assertIsNone(self.cache.find_one({"key": "kitsu:202"}))

            r3 = await show_details.get_kitsu_cast("202")
            self.assertNotIn("degraded", r3)
            self.assertIsNotNone(self.cache.find_one({"key": "kitsu:202"}))
            self.assertEqual(fake_client.get.await_count, 3)

    async def test_mal_cast_jikan_failure_not_cached_but_404_cached(self):
        req = httpx.Request("GET", "https://api.jikan.moe/v4/anime/303/characters")
        fake_client = Mock()
        fake_client.get = AsyncMock(side_effect=[
            httpx.Response(500, request=req),
            httpx.ReadTimeout("timeout"),
            httpx.Response(404, request=req),
        ])
        with (
            patch.object(root_db, "db", self.db),
            patch.object(jikan_api, "get_jikan_endpoints", return_value=["https://api.jikan.moe/v4"]),
            patch.object(jikan_api, "get_client", return_value=fake_client),
        ):
            r1 = await show_details.get_mal_cast("303")
            self.assertEqual(r1, [])
            self.assertIsNone(self.cache.find_one({"key": "mal:v2:303"}))

            r2 = await show_details.get_mal_cast("303")
            self.assertEqual(r2, [])
            self.assertIsNone(self.cache.find_one({"key": "mal:v2:303"}))

            r3 = await show_details.get_mal_cast("303")
            self.assertEqual(r3, [])
            self.assertIsNotNone(self.cache.find_one({"key": "mal:v2:303"}))

            # Other callers without raise_on_error still receive None on failure.
            fake_client.get = AsyncMock(return_value=httpx.Response(500, request=req))
            self.assertIsNone(await jikan_api.get_anime_characters("304"))


class TestA7AndA8DiscoveryRefreshAndSchedule(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = mongomock.MongoClient()["anisync_a7_a8"]
        self.app = Quart(__name__)
        discovery_handler._discovery_prefetch_task = None
        discovery_handler._fribb_refresh_task = None
        discovery_handler._discovery_wake_event = None
        discovery_handler._discovery_wake_loop = None
        discovery_handler._discovery_refresh_in_flight = False
        discovery_handler._discovery_last_finished_at = None

    async def asyncTearDown(self):
        for task in (discovery_handler._discovery_prefetch_task, discovery_handler._fribb_refresh_task):
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        discovery_handler._discovery_prefetch_task = None
        discovery_handler._fribb_refresh_task = None
        discovery_handler._discovery_wake_event = None
        discovery_handler._discovery_wake_loop = None
        discovery_handler._discovery_refresh_in_flight = False
        discovery_handler._discovery_last_finished_at = None

    async def test_expired_base_cache_wakes_loop_once_for_burst(self):
        past = datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=1)
        self.db.get_collection("discovery_catalogs_cache").insert_one({
            "catalog_id": "anisync_trending",
            "metas": [{"id": "kitsu:1", "name": "Show 1", "type": "series"}],
            "expires_at": past,
        })
        refresh_started = asyncio.Event()
        release_refresh = asyncio.Event()
        calls = 0

        async def fake_update():
            nonlocal calls
            calls += 1
            if calls == 2:
                refresh_started.set()
                await release_refresh.wait()

        real_sleep = asyncio.sleep
        user = {"uid": "u1", "enable_discovery_catalogs": True}
        with (
            patch.object(discovery_handler, "db", self.db),
            patch.object(discovery_handler, "update_discovery_catalogs_cache", side_effect=fake_update),
            patch.object(discovery_handler.asyncio, "sleep", AsyncMock()),
            patch.object(discovery_handler, "fribb_mappings_loop", AsyncMock()),
            patch.object(discovery_handler, "format_catalog_metas_async", AsyncMock(side_effect=lambda metas, *a, **k: metas)),
            patch("app.routes.catalog.formatting.get_known_nsfw_kitsu_ids", return_value=set()),
        ):
            discovery_handler.trigger_discovery_catalogs_prefetch()
            # Let initial startup run finish and enter the wake wait.
            for _ in range(20):
                if calls == 1 and not discovery_handler._discovery_refresh_in_flight:
                    break
                await real_sleep(0.01)
            self.assertEqual(calls, 1)
            # Simulate cooldown elapsed since the initial startup run finished.
            discovery_handler._discovery_last_finished_at = (
                discovery_handler._monotonic() - discovery_handler._DISCOVERY_WAKE_COOLDOWN_SECONDS
            )

            async with self.app.test_request_context("/u1/catalog/anime/anisync_trending.json"):
                await discovery_handler.handle_discovery_catalog(user, "u1", "anime", "anisync_trending", {})
                await asyncio.wait_for(refresh_started.wait(), timeout=1.0)
                # Burst while rebuild is in flight must not queue another rebuild.
                await discovery_handler.handle_discovery_catalog(user, "u1", "anime", "anisync_trending", {})
                await discovery_handler.handle_discovery_catalog(user, "u1", "anime", "anisync_trending", {})
                release_refresh.set()
                await real_sleep(0.05)

        self.assertEqual(calls, 2)

    async def test_wake_cooldown_ignores_wakes_within_600s_and_allows_after(self):
        now_mono = [1000.0]
        calls = 0

        async def fake_update():
            nonlocal calls
            calls += 1

        real_sleep = asyncio.sleep
        with (
            patch.object(discovery_handler, "update_discovery_catalogs_cache", side_effect=fake_update),
            patch.object(discovery_handler.asyncio, "sleep", AsyncMock()),
            patch.object(discovery_handler, "fribb_mappings_loop", AsyncMock()),
            patch.object(discovery_handler, "_monotonic", side_effect=lambda: now_mono[0]),
        ):
            discovery_handler.trigger_discovery_catalogs_prefetch()
            for _ in range(20):
                if calls == 1 and not discovery_handler._discovery_refresh_in_flight:
                    break
                await real_sleep(0.01)
            self.assertEqual(calls, 1)

            # Two wakes within 600s after a finished rebuild cause no second rebuild.
            now_mono[0] = 1100.0
            discovery_handler.trigger_discovery_catalogs_prefetch(wake=True)
            now_mono[0] = 1599.0
            discovery_handler.trigger_discovery_catalogs_prefetch(wake=True)
            await real_sleep(0.05)
            self.assertEqual(calls, 1)

            # A wake after the 600s cooldown triggers a rebuild.
            now_mono[0] = 1600.0
            discovery_handler.trigger_discovery_catalogs_prefetch(wake=True)
            for _ in range(20):
                if calls == 2:
                    break
                await real_sleep(0.01)
            self.assertEqual(calls, 2)

    async def test_expired_computed_empty_schedule_day_returns_empty_not_base(self):
        past = datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=1)
        self.db.get_collection("discovery_catalogs_cache").insert_one({
            "catalog_id": "anisync_schedule",
            "metas": [{"id": "kitsu:1", "name": "Monday Show", "type": "series", "airing_day": "Monday"}],
            "expires_at": past,
        })
        user = {"uid": "u1", "enable_discovery_catalogs": True}
        with (
            patch.object(discovery_handler, "db", self.db),
            patch.object(discovery_handler, "trigger_discovery_catalogs_prefetch") as trigger,
            patch.object(discovery_handler, "format_catalog_metas_async", AsyncMock(side_effect=lambda metas, *a, **k: metas)),
        ):
            async with self.app.test_request_context("/u1/catalog/anime/anisync_schedule/genre=Sunday.json"):
                resp = await discovery_handler.handle_discovery_catalog(
                    user, "u1", "anime", "anisync_schedule", {"genre": "Sunday"},
                )
        body = await resp.get_json()
        self.assertEqual(body["metas"], [])
        cc = resp.headers.get("Cache-Control", "")
        self.assertIn("max-age=30", cc)
        self.assertNotIn("stale-while-revalidate", cc)
        trigger.assert_called_once_with(wake=True)


class TestA9ExcludedKeywordsPunctuation(unittest.TestCase):
    def test_punctuation_keywords_and_word_boundaries(self):
        user_18 = {"excluded_keywords": ["18+"]}
        for title in ("18+Anime", "18+ ", "Show 18+ Movie", "Show 18+"):
            with self.subTest(title=title):
                self.assertTrue(excluded_by_user({"name": title}, user_18))

        user_re_colon = {"excluded_keywords": ["Re:"]}
        for title in ("Re:Zero", "The Re:Zero", "Zero Re:"):
            with self.subTest(title=title):
                self.assertTrue(excluded_by_user({"name": title}, user_re_colon))

        self.assertFalse(excluded_by_user({"name": "Return"}, {"excluded_keywords": ["Re"]}))
        self.assertFalse(excluded_by_user({"name": "party"}, {"excluded_keywords": ["art"]}))


class TestA10RecommendationStableShuffle(unittest.IsolatedAsyncioTestCase):
    async def test_seeded_shuffle_stable_across_pages_and_distinct_per_catalog(self):
        app = Quart(__name__)
        items = [{"id": f"kitsu:{i}", "name": f"Anime {i}", "type": "series"} for i in range(1, 13)]
        cache = {"rec_items": list(items), "loved_items": list(items)}
        user = {
            "uid": "user-a10",
            "enable_recommendations": True,
            "catalog_configs": {
                "anisync_rec": {"shuffle": True},
                "anisync_loved": {"shuffle": True},
            },
        }

        async def fetch(catalog_id: str, skip: int, limit: int):
            async with app.test_request_context(f"/user-a10/catalog/anime/{catalog_id}.json?limit={limit}"):
                resp = await rec_route.handle_recommendations_catalog(
                    user, "user-a10", "anime", catalog_id, {"skip": str(skip), "limit": str(limit)},
                )
            return [m["id"] for m in (await resp.get_json())["metas"]]

        with (
            patch.object(rec_route, "get_cached_recommendations", return_value=cache),
            patch.object(rec_route, "trigger_recommendation_update_background"),
            patch.object(rec_route, "apply_catalog_dub_filter", AsyncMock(side_effect=lambda m, *a, **k: m)),
            patch.object(rec_route, "apply_content_filters", AsyncMock(side_effect=lambda m, *a, **k: m)),
            patch.object(rec_route, "format_catalog_metas_async", AsyncMock(side_effect=lambda m, *a, **k: m)),
        ):
            page1 = await fetch("anisync_rec", 0, 6)
            page2 = await fetch("anisync_rec", 6, 6)
            loved = await fetch("anisync_loved", 0, 12)

        combined = page1 + page2
        self.assertEqual(len(combined), 12)
        self.assertEqual(len(set(combined)), 12)
        self.assertEqual(set(combined), {m["id"] for m in items})
        self.assertNotEqual(combined, loved)


class TestA11StremioRetryFreshResult(unittest.IsolatedAsyncioTestCase):
    async def test_retry_after_invalid_key_starts_with_fresh_result(self):
        db = mongomock.MongoClient()["anisync_a11"]
        uid = "stremio_user_a11"
        col = db.get_collection("stremio_grants")
        col.insert_one({
            "_id": uid,
            "link_id": "link-1",
            "auth_key": "old-key",
            "watched_sync_enabled": True,
            "watched_consent": "consent-1",
            "watched_request": 1,
            "watched_due_at": datetime.now(UTC) - timedelta(seconds=10),
        })

        attempts = 0

        async def fake_sync(_provider, _grant, _mode, result, _before_write, on_progress=None, clock=None):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                # Two titles were written and checkpointed before the key expired mid-push.
                result.written = 4
                result.titles_updated = 2
                result.record_updated(WatchedTitle("1", "series", 2, 12, "Show A"), "Episodes 1-2")
                result.record_updated(WatchedTitle("2", "series", 2, 12, "Show B"), "Episodes 1-2")
                result.partial = True
                result.retry = True
                result.skipped_foreign = 2
                raise stremio_api.InvalidKey()
            result.titles = 3
            result.written += 1
            result.titles_updated += 1
            result.record_updated(WatchedTitle("3", "series", 1, 12, "Show C"), "Episode 1")
            result.record_synced(WatchedTitle("1", "series", 2, 12, "Show A"))
            result.skipped_foreign += 1

        finished = {}

        def fake_finish(provider, grant, mode, result, status):
            finished["status"] = status
            finished["result"] = result

        with (
            patch.object(watched_push, "grants", return_value=col),
            patch.object(watched_push, "_sync", side_effect=fake_sync),
            patch.object(watched_push, "renew_write_lease", return_value=True),
            patch.object(watched_push, "_finish", side_effect=fake_finish),
            patch("app.services.stremio_renewal.renew_stremio_session", AsyncMock(return_value="new-key")),
        ):
            await watched_push._run_claimed(uid, "stremio", "watched-push:stremio:" + uid, "owner-1")

        self.assertEqual(attempts, 2)
        self.assertEqual(finished["status"], "ok")
        self.assertFalse(finished["result"].partial)
        self.assertFalse(finished["result"].retry)
        self.assertEqual(finished["result"].skipped_foreign, 1)
        # Writes from before the key renewal still count in the summary.
        self.assertEqual(finished["result"].written, 5)
        self.assertEqual(finished["result"].titles_updated, 3)
        self.assertEqual([item["id"] for item in finished["result"].updated_items], ["1", "2", "3"])
        statuses = {item["id"]: item["status"] for item in finished["result"].checked_items}
        self.assertEqual(statuses, {"1": "updated", "2": "updated", "3": "updated"})


class TestA12AndA18RecommendationsCache(unittest.IsolatedAsyncioTestCase):
    async def test_popular_fallbacks_store_tags_and_filter_hidden_tag(self):
        from app.services.recommendations import cache as rec_cache

        saved = []
        media = {
            "id": 1234,
            "idMal": 5678,
            "status": "FINISHED",
            "format": "TV",
            "duration": 24,
            "episodes": 12,
            "averageScore": 82,
            "genres": ["Action", "Fantasy"],
            "tags": [{"name": "Isekai", "rank": 90}, {"name": "Minor", "rank": 20}],
            "isAdult": False,
            "popularity": 50000,
            "startDate": {"year": 2024},
            "title": {"english": "Another World", "romaji": "Isekai Show"},
            "coverImage": {"large": "https://img.example/1.jpg"},
            "bannerImage": None,
            "description": "Test",
        }
        with (
            patch.object(anilist_api, "_gql", AsyncMock(return_value={"data": {"Page": {"media": [media]}}})),
            patch.object(rec_cache, "_save_popular_pool", side_effect=lambda items: saved.extend(items)),
        ):
            await rec_cache.update_popular_fallbacks_cache()

        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]["tags"], ["Isekai"])
        self.assertTrue(excluded_by_user(saved[0], {"excluded_tags": ["Isekai"]}))
        self.assertFalse(excluded_by_user(saved[0], {"excluded_tags": ["Mecha"]}))

    def test_manifest_survives_pymongo_error_in_background_trigger(self):
        from pymongo.errors import PyMongoError

        from app.routes.manifest.builder import build_user_manifest
        from app.services.recommendations import cache as rec_cache

        user = {
            "uid": "u_a18",
            "enable_recommendations": True,
            "enable_catalogs": True,
            "tracking_events_enabled": True,
        }
        bad_col = Mock()
        bad_col.find_one.side_effect = PyMongoError("mongo blip")
        with (
            patch.object(rec_cache, "get_user", return_value=user),
            patch.object(rec_cache, "recommendations_cache_collection", bad_col),
            patch("app.routes.manifest.builder.filter_user_catalogs", return_value=[]),
        ):
            manifest = build_user_manifest("u_a18", user)
        self.assertEqual(manifest["id"], "com.anisync.stremio")


class TestA13AndA20ShowPageCatalogs(unittest.IsolatedAsyncioTestCase):
    async def test_failed_fetch_returns_short_cache_control(self):
        from app.services import show_page_catalogs as spc

        app = Quart(__name__)
        spc._inflight_fetches.clear()
        with (
            patch.object(spc, "_read_raw_cache", return_value=None),
            patch.object(spc, "_fetch_genre_raw", AsyncMock(return_value=([], False, True))),
        ):
            async with app.test_request_context("/u1/catalog/anime/anisync_genre/genre=Action.json"):
                resp = await spc.handle_show_page_catalog(
                    {"uid": "u1"}, "u1", "anime", "anisync_genre", {"genre": "Action"},
                )
        self.assertEqual(await resp.get_json(), {"metas": []})
        cc = resp.headers.get("Cache-Control", "")
        self.assertIn("max-age=30", cc)
        self.assertNotIn("stale-while-revalidate", cc)

    async def test_slow_cold_fetch_times_out_and_caches_in_background(self):
        from app.services import show_page_catalogs as spc

        app = Quart(__name__)
        spc._inflight_fetches.clear()
        release = asyncio.Event()
        written = {}
        fetch_calls = 0

        async def slow_fetch(_studio_id):
            nonlocal fetch_calls
            fetch_calls += 1
            await release.wait()
            return ([{"id": 99, "type": "ANIME", "isAdult": False}], False, False)

        with (
            patch.object(spc, "_REQUEST_WAIT_SECONDS", 0.05),
            patch.object(spc, "_read_raw_cache", return_value=None),
            patch.object(spc, "_write_raw_cache", side_effect=lambda k, v: written.__setitem__(k, v)),
            patch.object(spc, "_fetch_studio_raw", side_effect=slow_fetch),
        ):
            async with app.test_request_context("/u1/catalog/anime/anisync_studio/studio=al:5.json"):
                resp1 = await spc.handle_show_page_catalog(
                    {"uid": "u1"}, "u1", "anime", "anisync_studio", {"studio": "al:5"},
                )
                resp2 = await spc.handle_show_page_catalog(
                    {"uid": "u1"}, "u1", "anime", "anisync_studio", {"studio": "al:5"},
                )
            self.assertEqual(await resp1.get_json(), {"metas": []})
            self.assertEqual(await resp2.get_json(), {"metas": []})
            self.assertIn("max-age=30", resp1.headers.get("Cache-Control", ""))
            self.assertEqual(fetch_calls, 1)

            release.set()
            await asyncio.sleep(0.05)

        self.assertIn("studio:al:5", written)
        self.assertEqual(len(written["studio:al:5"]), 1)


class TestA14TvdbEpisodeStills(unittest.TestCase):
    def test_tvdb_still_used_for_tvdb_id_match_not_season_guess(self):
        from app.routes.meta import stremio as stremio_meta

        tvdb_ep = {"id": 9001, "seasonNumber": 1, "number": 1, "image": "https://artworks.thetvdb.com/still.jpg"}
        by_id = {9001: tvdb_ep}
        by_se = {(1, 1): tvdb_ep}

        ep_id, by_id_flag = stremio_meta._match_tvdb_episode_with_source(
            {"tvdbId": 9001, "episodeNumber": 1},
            1,
            1,
            False,
            by_id,
            by_se,
            {},
            allow_season_one_fallback=True,
            episode_airdate=None,
        )
        self.assertEqual(ep_id, tvdb_ep)
        self.assertTrue(by_id_flag)

        ep_guess, guess_flag = stremio_meta._match_tvdb_episode_with_source(
            {"episodeNumber": 1},
            1,
            1,
            False,
            by_id,
            by_se,
            {},
            allow_season_one_fallback=True,
            episode_airdate=None,
        )
        self.assertEqual(ep_guess, tvdb_ep)
        self.assertFalse(guess_flag)

        # Existing _match_tvdb_episode still returns dict | None.
        self.assertIs(
            stremio_meta._match_tvdb_episode(
                {"tvdbId": 9001}, 1, 1, False, by_id, by_se, {},
                allow_season_one_fallback=True, episode_airdate=None,
            ),
            tvdb_ep,
        )

        # Verify actual video mapping in map_kitsu_to_stremio uses still for tvdbId match and skips it for guess.
        kitsu_data = {
            "data": {
                "id": "10",
                "attributes": {
                    "canonicalTitle": "Test Show",
                    "subtype": "TV",
                    "status": "finished",
                    "episodeCount": 1,
                    "startDate": "2024-01-01",
                },
            },
            "included": [
                {"type": "episodes", "id": "ep1", "attributes": {"number": 1, "canonicalTitle": "Ep 1", "airdate": "2024-01-01"}},
            ],
        }
        meta_by_id = stremio_meta.map_kitsu_to_stremio(
            kitsu_data,
            "kitsu:10",
            anizp_data={"episodes": {"1": {"tvdbId": 9001, "episodeNumber": 1}}},
            tvdb_episodes=[tvdb_ep],
            episodes_provider="anizp",
        )
        self.assertEqual(meta_by_id["videos"][0]["thumbnail"], "https://artworks.thetvdb.com/still.jpg")

        meta_by_guess = stremio_meta.map_kitsu_to_stremio(
            kitsu_data,
            "kitsu:10",
            anizp_data={"episodes": {"1": {"episodeNumber": 1}}},
            tvdb_episodes=[tvdb_ep],
            episodes_provider="anizp",
        )
        self.assertNotEqual(meta_by_guess["videos"][0]["thumbnail"], "https://artworks.thetvdb.com/still.jpg")


class TestA15ThemeRowHiddenTag(unittest.IsolatedAsyncioTestCase):
    async def test_hidden_tag_excluded_from_theme_allowed_ai_and_refresh(self):
        from app.services.recommendations.pipeline import theme_rows
        from app.services.recommendations.themes import theme_allowed

        user = {
            "uid": "u_a15",
            "enable_recommendations": True,
            "rec_theme_rows": 1,
            "excluded_tags": ["Isekai"],
            "excluded_keywords": ["18+"],
        }
        self.assertFalse(theme_allowed({"genre": "Fantasy", "tag": "Isekai", "title": "Fantasy Isekai"}, user))
        self.assertFalse(theme_allowed({"genre": "Fantasy", "tag": "Magic", "title": "18+ Magic"}, user))
        self.assertTrue(theme_allowed({"genre": "Fantasy", "tag": "Magic", "title": "Fantasy Magic"}, user))

        # _validate_ai keeps 3-arg compatibility and filters hidden tags when tags is passed.
        ai_raw = {"themes": [{"kind": "core", "genre": "Fantasy", "tag": "Isekai", "title": "Other Worlds"}]}
        self.assertIn("core", theme_rows._validate_ai(ai_raw, frozenset({"Fantasy"}), []))
        self.assertNotIn("core", theme_rows._validate_ai(ai_raw, frozenset({"Fantasy"}), [], tags=frozenset({"Magic"})))

        profile = {
            ("genre", "Fantasy"): 10.0,
            ("genre", "Action"): 8.0,
            ("tag", "Isekai"): 20.0,
            ("tag", "Magic"): 15.0,
        }
        prepared = Mock(profile=profile, features={})
        fake_items = [{"id": f"kitsu:{i}", "anilist_id": str(i), "name": f"Show {i}"} for i in range(1, 10)]
        with patch.object(theme_rows, "_fill_theme", AsyncMock(return_value=fake_items)):
            result = await theme_rows.refresh_theme_rows(user, {}, {}, (set(), set(), set()), prepared, [])

        self.assertIn("anisync_theme_1", result)
        self.assertNotEqual(result["anisync_theme_1"]["tag"], "Isekai")
        self.assertEqual(result["anisync_theme_1"]["tag"], "Magic")


class TestA16ThemeSettingsNormalization(unittest.IsolatedAsyncioTestCase):
    async def test_legacy_theme_sort_and_shuffle_apply_to_theme_2(self):
        app = Quart(__name__)
        items = [
            {"id": "kitsu:1", "name": "B Show", "score": 7.0, "year": 2024, "type": "series", "is_adult": False, "adult_known": True},
            {"id": "kitsu:2", "name": "A Show", "score": 9.0, "year": 2024, "type": "series", "is_adult": False, "adult_known": True},
        ]
        user = {
            "uid": "u_a16",
            "enable_recommendations": True,
            "rec_theme_rows": 2,
            "catalog_configs": {
                "anisync_theme": {"sort_by": "score", "sort_order": "desc"},
            },
        }
        theme_map = {
            "anisync_theme_2": {"genre": "Action", "tag": "Magic", "title": "Action Magic", "items": list(items)},
        }
        with (
            patch.object(rec_route, "read_theme_map", return_value=theme_map),
            patch.object(rec_route, "trigger_recommendation_update_background"),
            patch.object(rec_route, "apply_catalog_dub_filter", AsyncMock(side_effect=lambda m, *a, **k: m)),
            patch.object(rec_route, "apply_content_filters", AsyncMock(side_effect=lambda m, *a, **k: m)),
            patch.object(rec_route, "format_catalog_metas_async", AsyncMock(side_effect=lambda m, *a, **k: m)),
        ):
            async with app.test_request_context("/u_a16/catalog/anime/anisync_theme_2.json"):
                resp = await rec_route.handle_recommendations_catalog(
                    user, "u_a16", "anime", "anisync_theme_2", {},
                )
            async with app.test_request_context("/u_a16/catalog/anime/anisync_theme_3.json"):
                resp_out = await rec_route.handle_recommendations_catalog(
                    user, "u_a16", "anime", "anisync_theme_3", {},
                )
        metas = (await resp.get_json())["metas"]
        self.assertEqual([m["id"] for m in metas], ["kitsu:2", "kitsu:1"])
        self.assertEqual((await resp_out.get_json())["metas"], [])


class TestA17KitsuNsfwFlag(unittest.IsolatedAsyncioTestCase):
    async def test_kitsu_nsfw_without_r18_treated_as_adult_and_hidden(self):
        from app.routes.catalog.watchlist import kitsu as kitsu_wl
        from app.services.recommendations.history import _kitsu_show

        self.assertIn("nsfw", kitsu_api.ANIME_FIELDS)
        show = _kitsu_show(
            {"kitsu_id": "77", "status": "completed", "anime": {"canonicalTitle": "Spicy", "ageRating": "R", "nsfw": True}},
            "english",
        )
        self.assertTrue(show["is_adult"])

        app = Quart(__name__)
        user = {
            "uid": "u_a17",
            "kitsu_link_id": "link-1",
            "kitsu_enabled": True,
            "hide_nsfw": True,
            "catalogs": ["kitsu_favourites"],
        }
        entries = [
            {"kitsu_id": "77", "anime": {"canonicalTitle": "Spicy", "ageRating": "R", "nsfw": True}},
            {"kitsu_id": "78", "anime": {"canonicalTitle": "Safe", "ageRating": "PG", "nsfw": False}},
        ]
        library = Mock(entries=entries)
        with (
            patch.object(kitsu_wl, "active_kitsu_link", return_value="link-1"),
            patch.object(kitsu_wl, "get_cached_kitsu_favorites", AsyncMock(return_value=library)),
            patch.object(kitsu_wl, "kitsu_link_is_current", return_value=True),
            patch.object(kitsu_wl, "apply_catalog_dub_filter", AsyncMock(side_effect=lambda m, *a, **k: m)),
            patch.object(kitsu_wl, "format_catalog_metas_async", AsyncMock(side_effect=lambda m, *a, **k: m)),
        ):
            async with app.test_request_context("/u_a17/catalog/anime/kitsu_favourites.json"):
                resp = await kitsu_wl.handle_kitsu_catalog(
                    user, "u_a17", "anime", "kitsu_favourites", {},
                )
        metas = (await resp.get_json())["metas"]
        self.assertEqual([m["id"] for m in metas], ["kitsu:78"])


class TestA19SameOriginChecks(unittest.IsolatedAsyncioTestCase):
    async def test_destructive_posts_require_same_origin_or_referer(self):
        from app.routes.ui.routes import ui_bp

        app = Quart(__name__)
        app.secret_key = "test-secret"
        app.register_blueprint(auth_bp)
        app.register_blueprint(ui_bp)
        host = Config.REDIRECT_URL
        origin = f"{Config.PROTOCOL}://{host}"
        client = app.test_client()

        for path in ("/delete-account", "/disconnect-mal", "/disconnect-anilist", "/disconnect-simkl"):
            with self.subTest(path=path):
                # Cross-origin POST refused with 403.
                r_bad = await client.post(path, headers={"Host": host, "Origin": "https://evil.example"})
                self.assertEqual(r_bad.status_code, 403)

                # Missing both Origin and Referer refused with 403 (matches /disconnect-kitsu).
                r_none = await client.post(path, headers={"Host": host})
                self.assertEqual(r_none.status_code, 403)

                # Same-origin Origin passes the check (hits unauthenticated redirect, not 403).
                r_ok = await client.post(path, headers={"Host": host, "Origin": origin})
                self.assertNotEqual(r_ok.status_code, 403)

                # No Origin, same-origin Referer passes the check.
                r_ref = await client.post(path, headers={"Host": host, "Referer": f"{origin}/configure"})
                self.assertNotEqual(r_ref.status_code, 403)

        # Legacy host in ADDON_LEGACY_HOSTS works when Host + Origin match it.
        with patch.object(Config, "ADDON_LEGACY_HOSTS", ("legacy.example",)):
            r_legacy = await client.post(
                "/disconnect-mal",
                headers={"Host": "legacy.example", "Origin": f"{Config.PROTOCOL}://legacy.example"},
            )
            self.assertNotEqual(r_legacy.status_code, 403)


class TestA21ColdDiscoveryNoInlineBlock(unittest.IsolatedAsyncioTestCase):
    async def test_cold_cache_returns_empty_and_triggers_background_refresh(self):
        db = mongomock.MongoClient()["anisync_a21"]
        app = Quart(__name__)
        user = {"uid": "u_a21", "enable_discovery_catalogs": True}
        with (
            patch.object(discovery_handler, "db", db),
            patch.object(discovery_handler, "trigger_discovery_catalogs_prefetch") as trigger,
            patch.object(discovery_handler, "update_discovery_catalogs_cache", AsyncMock()) as rebuild,
        ):
            async with app.test_request_context("/u_a21/catalog/anime/anisync_trending.json"):
                resp = await discovery_handler.handle_discovery_catalog(
                    user, "u_a21", "anime", "anisync_trending", {},
                )
        self.assertEqual(await resp.get_json(), {"metas": []})
        self.assertIn("max-age=30", resp.headers.get("Cache-Control", ""))
        trigger.assert_called_once_with(wake=True)
        rebuild.assert_not_awaited()


class TestA22PlaybackEventsDefaultAndThreshold(unittest.TestCase):
    def test_new_account_has_events_on_revision_and_manifest_resources(self):
        from app.routes.manifest.builder import build_user_manifest
        from app.services.db import events as events_db

        db = mongomock.MongoClient()["anisync_a22_new"]
        col = db.get_collection("users")
        with patch.object(db_users, "users_collection", col):
            ok = db_users.insert_user({"uid": "new_u1"})
        self.assertTrue(ok)
        doc = col.find_one({"uid": "new_u1"})
        self.assertIs(doc["tracking_events_enabled"], True)
        self.assertTrue(doc.get("tracking_events_revision"))
        self.assertTrue(events_db.tracking_events_enabled(doc))

        manifest = build_user_manifest("new_u1", doc, schedule_recommendations=False)
        res_names = [r["name"] if isinstance(r, dict) else r for r in manifest["resources"]]
        self.assertIn("player", res_names)
        self.assertIn("library", res_names)

        # Guest stays off and has no player/library resources.
        with patch.object(db_users, "users_collection", col):
            db_users.insert_user({"uid": "guest_u1", "is_guest": True})
        guest = col.find_one({"uid": "guest_u1"})
        self.assertFalse(events_db.tracking_events_enabled(guest))
        guest_manifest = build_user_manifest("guest_u1", guest, schedule_recommendations=False)
        guest_res = [r["name"] if isinstance(r, dict) else r for r in guest_manifest["resources"]]
        self.assertNotIn("player", guest_res)
        self.assertNotIn("library", guest_res)

    def test_existing_account_without_choice_stays_off(self):
        from app.services.db import events as events_db

        # Existing accounts that never chose keep events off, so subtitle sync stays immediate.
        self.assertFalse(events_db.tracking_events_enabled({"uid": "u_unset"}))
        self.assertFalse(events_db.tracking_events_enabled({"uid": "u_off", "tracking_events_enabled": False}))
        self.assertTrue(events_db.tracking_events_enabled({"uid": "u_on", "tracking_events_enabled": True}))
        self.assertFalse(events_db.tracking_events_enabled({"uid": "g", "is_guest": True, "tracking_events_enabled": True}))
        self.assertFalse(hasattr(events_db, "enable_tracking_events_default"))

    def test_threshold_defaults_to_75(self):
        from app.services.progress_sync import DEFAULT_TRACKING_THRESHOLD, tracking_threshold

        self.assertEqual(DEFAULT_TRACKING_THRESHOLD, 75)
        self.assertEqual(tracking_threshold(None), 75)
        self.assertEqual(tracking_threshold("bad"), 75)
        self.assertEqual(tracking_threshold(85), 85)

    def test_guest_config_form_does_not_write_tracking_events_fields(self):
        from app.routes.ui.config_form import handle_configure_form
        from tests.phase6a_test_support import isolated_configure_save

        guest = {"uid": "guest_u2", "is_guest": True, "manifest_token": "tok_g"}
        with isolated_configure_save(guest) as save:
            asyncio.run(
                handle_configure_form(
                    guest,
                    {"tracking_events_enabled": "true", "tracking_events_threshold": "90"},
                )
            )
        self.assertNotIn("tracking_events_enabled", guest)
        self.assertNotIn("tracking_events_revision", guest)
        self.assertNotIn("tracking_events_threshold", guest)
        for _sel, update in save.writes:
            set_fields = update.get("$set") or {}
            self.assertNotIn("tracking_events_enabled", set_fields)
            self.assertNotIn("tracking_events_revision", set_fields)
            self.assertNotIn("tracking_events_threshold", set_fields)


if __name__ == "__main__":
    unittest.main()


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
