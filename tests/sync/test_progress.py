import tests  # noqa: F401  isort: skip

import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

from pymongo.errors import DuplicateKeyError, PyMongoError

from app.factory import create_app
from app.routes.install_access import InstallAccess
from app.routes.manifest.builder import build_user_manifest
from app.routes.ui.config_form import handle_configure_form
from app.routes.utils import _rate_limit_buckets
from app.services import progress_sync
from app.services.anilist_service import UpdateStatus
from app.services.anilist_service import UpdateStatus as AniListStatus
from app.services.db import scrobble_debounce
from app.services.mal_service import UpdateStatus as MALStatus
from app.services.simkl_service import UpdateStatus as SimklStatus
from app.services.sync_result import TrackerResult
from tests.support.config_page import isolated_configure_save


class TestTrackerSyncProgress(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.app = create_app()
        for target in (
            "app.routes.subtitles.claim_scrobble",
            "app.services.db.update_user_fields",
            "app.services.db.update_user_watchlist_cache_progress",
        ):
            mock = patch(target, return_value="owner")
            mock.start()
            self.addCleanup(mock.stop)

    async def test_configure_form_saves_sync_progress_flags(self):
        user = {
            "uid": "u1",
            "mal_sync_progress": True,
            "anilist_sync_progress": True,
            "simkl_sync_progress": True,
        }
        form = {
            "mal_sync_progress": "false",
            "anilist_sync_progress": "false",
            "simkl_sync_progress": "true",
        }
        with isolated_configure_save(user):
            await handle_configure_form(user, form)
        self.assertFalse(user["mal_sync_progress"])
        self.assertFalse(user["anilist_sync_progress"])
        self.assertTrue(user["simkl_sync_progress"])

    async def test_configure_form_omitted_flags_preserve_existing(self):
        user = {
            "uid": "u1",
            "mal_sync_progress": False,
            "anilist_sync_progress": True,
        }
        form = {
            "simkl_sync_progress": "false",
        }
        with isolated_configure_save(user):
            await handle_configure_form(user, form)
        self.assertFalse(user["mal_sync_progress"])
        self.assertTrue(user["anilist_sync_progress"])
        self.assertFalse(user["simkl_sync_progress"])

    async def test_subtitles_all_sync_disabled_early_exit_no_resolvers(self):
        user = {
            "uid": "u_nosync",
            "manifest_token": "tok_nosync",
            "tracking_events_enabled": False,
            "mal_access_token": "tok_mal",
            "mal_enabled": True,
            "mal_sync_progress": False,
            "anilist_token": "tok_al",
            "anilist_enabled": True,
            "anilist_sync_progress": False,
            "simkl_access_token": "tok_simkl",
            "simkl_enabled": True,
            "simkl_sync_progress": False,
        }
        with (
            patch("app.routes.install_access.lookup_user_key", return_value=(user, "token")),
            patch("app.routes.subtitles.release_scrobble") as release,
            patch("app.lib.id_resolver.resolve_mal_to_kitsu", AsyncMock()) as mock_mal_resolver,
            patch("app.services.progress_sync.sync_mal", AsyncMock()) as mock_sync_mal,
            patch("app.services.progress_sync.sync_anilist", AsyncMock()) as mock_sync_al,
        ):
            async with self.app.test_client() as tc:
                resp = await tc.get("/tok_nosync/subtitles/series/mal:1234:2.json")
            self.assertEqual(resp.status_code, 200)
            data = await resp.get_json()
            self.assertEqual(data, {"subtitles": []})
            # Resolver must NEVER be called when all sync is disabled
            mock_mal_resolver.assert_not_called()
            mock_sync_mal.assert_not_called()
            mock_sync_al.assert_not_called()
            # Debounce key must be cleared on early exit
            release.assert_called_once_with("u_nosync", "mal:1234:2", 2, "owner")

    async def test_subtitles_selective_sync_anilist_off_mal_on(self):
        user = {
            "uid": "u_selective",
            "manifest_token": "tok_selective",
            "tracking_events_enabled": False,
            "mal_access_token": "tok_mal",
            "mal_enabled": True,
            "mal_sync_progress": True,
            "anilist_token": "tok_al",
            "anilist_enabled": True,
            "anilist_sync_progress": False,
        }
        with (
            patch("app.routes.install_access.lookup_user_key", return_value=(user, "token")),
            patch("app.lib.id_resolver.resolve_mal_to_kitsu", AsyncMock(return_value="7442")),
            patch("app.services.progress_sync.resolve", AsyncMock(return_value=("16498", "16498"))),
            patch("app.services.db.get_cached_ids", return_value=None),
            patch("app.services.db.cache_ids"),
            patch("app.services.progress_sync.sync_mal", AsyncMock(return_value=UpdateStatus.OK)) as mock_sync_mal,
            patch("app.services.progress_sync.sync_anilist", AsyncMock(return_value=UpdateStatus.OK)) as mock_sync_al,
        ):
            async with self.app.test_client() as tc:
                resp = await tc.get("/tok_selective/subtitles/series/mal:16498:3.json")
            self.assertEqual(resp.status_code, 200)
            mock_sync_mal.assert_awaited_once()
            mock_sync_al.assert_not_called()

    async def test_subtitles_master_disabled_prevents_sync_even_if_flag_true(self):
        user = {
            "uid": "u_master_off",
            "manifest_token": "tok_master_off",
            "tracking_events_enabled": False,
            "anilist_token": "tok_al",
            "anilist_enabled": False,
            "anilist_sync_progress": True,
        }
        with (
            patch("app.routes.install_access.lookup_user_key", return_value=(user, "token")),
            patch("app.lib.id_resolver.resolve_anilist_to_kitsu", AsyncMock()) as mock_al_resolver,
            patch("app.services.progress_sync.sync_anilist", AsyncMock()) as mock_sync_al,
        ):
            async with self.app.test_client() as tc:
                resp = await tc.get("/tok_master_off/subtitles/series/anilist:16498:1.json")
            self.assertEqual(resp.status_code, 200)
            mock_al_resolver.assert_not_called()
            mock_sync_al.assert_not_called()

    async def test_subtitles_default_backwards_compatible(self):
        # User without explicit *_sync_progress fields defaults to syncing
        user = {
            "uid": "u_legacy",
            "manifest_token": "tok_legacy",
            "tracking_events_enabled": False,
            "anilist_token": "tok_al",
            "anilist_enabled": True,
        }
        with (
            patch("app.routes.install_access.lookup_user_key", return_value=(user, "token")),
            patch("app.lib.id_resolver.resolve_anilist_to_kitsu", AsyncMock(return_value="7442")),
            patch("app.services.progress_sync.resolve", AsyncMock(return_value=("16498", "16498"))),
            patch("app.services.db.get_cached_ids", return_value=None),
            patch("app.services.db.cache_ids"),
            patch("app.services.progress_sync.sync_anilist", AsyncMock(return_value=UpdateStatus.OK)) as mock_sync_al,
        ):
            async with self.app.test_client() as tc:
                resp = await tc.get("/tok_legacy/subtitles/series/anilist:16498:1.json")
            self.assertEqual(resp.status_code, 200)
            mock_sync_al.assert_awaited_once()

    def test_manifest_preserves_catalogues_when_sync_progress_is_false(self):
        user = {
            "uid": "u_cat",
            "manifest_token": "tok_cat",
            "anilist_token": "tok_al",
            "anilist_enabled": True,
            "anilist_sync_progress": False,
            "enable_catalogs": True,
        }
        manifest = build_user_manifest("u_cat", user)
        al_catalogs = [c["id"] for c in manifest.get("catalogs", []) if c["id"].startswith("anilist_")]
        self.assertGreater(len(al_catalogs), 0)
        self.assertIn("anilist_watching", al_catalogs)


class TestParseStremioId(unittest.TestCase):
    def test_supported_prefixes_and_id_forms(self):
        for source in ("kitsu", "mal", "anilist", "simkl"):
            with self.subTest(source=source):
                self.assertEqual(
                    progress_sync.parse_stremio_id(f"{source}:123"), progress_sync.ParsedId(source, "123", 1)
                )
                self.assertEqual(
                    progress_sync.parse_stremio_id(f"{source}:123:5"), progress_sync.ParsedId(source, "123", 5)
                )
                self.assertEqual(
                    progress_sync.parse_stremio_id(f"{source}%3A123%3A2%3A5/filename"),
                    progress_sync.ParsedId(source, "123", 5, 2),
                )

    def test_bad_ids_and_episode_fallback(self):
        for bad in ("tt123:5", "kitsu:", "mal:abc:5", "simkl:1234567890123:1", "kitsu:¹:5"):
            with self.subTest(bad=bad):
                self.assertIsNone(progress_sync.parse_stremio_id(bad))
        for bad in ("junk", "1000000", "²"):
            self.assertEqual(progress_sync.parse_stremio_id(f"mal:123:{bad}").episode, 1)
        self.assertEqual(progress_sync.parse_stremio_id("mal:123:1000000:999999").episode, 999999)
        self.assertIsNone(progress_sync.parse_stremio_id("mal:123:1000000:999999").season)


class TestScrobbleDebounce(unittest.TestCase):
    def test_fresh_claim_conflicts_expiry_allows_takeover_and_release_is_owned(self):
        row = {}
        first = datetime(2026, 1, 1, tzinfo=UTC)

        def update(query, fields, *, upsert):
            self.assertTrue(upsert)
            if row and row["claimed_at"] > query["claimed_at"]["$lte"]:
                raise DuplicateKeyError("fresh claim")
            row.update(fields["$set"])

        def delete(query):
            if query["owner"] == row["owner"]:
                row.clear()

        key = ("canonical_uid", "kitsu:123", 1)
        with (
            patch.object(scrobble_debounce, "_collection", MagicMock()) as collection,
            patch.object(scrobble_debounce, "datetime", wraps=datetime) as clock,
        ):
            scrobble_debounce._ensure_indexes.cache_clear()
            self.addCleanup(scrobble_debounce._ensure_indexes.cache_clear)
            collection.update_one.side_effect = update
            collection.delete_one.side_effect = delete
            clock.now.side_effect = [first, first + timedelta(seconds=4), first + timedelta(seconds=5)]
            owner = scrobble_debounce.claim_scrobble(*key)
            self.assertIsNotNone(owner)
            self.assertIsNone(scrobble_debounce.claim_scrobble(*key))
            successor = scrobble_debounce.claim_scrobble(*key)
            self.assertNotEqual(owner, successor)
            scrobble_debounce.release_scrobble(*key, owner)
            self.assertEqual(row["owner"], successor)
            scrobble_debounce.release_scrobble(*key, successor)
            self.assertFalse(row)
            self.assertEqual(collection.create_index.call_count, 2)
            collection.create_index.assert_any_call("claimed_at", expireAfterSeconds=60)

    def test_database_error_allows_sync(self):
        with patch.object(scrobble_debounce, "_ensure_indexes", side_effect=PyMongoError("secret details")):
            with self.assertLogs() as logs:
                self.assertIsNotNone(scrobble_debounce.claim_scrobble("uid", "mal:123", 1))
        self.assertNotIn("secret", logs.output[0])


class TestSubtitleSync(unittest.IsolatedAsyncioTestCase):
    async def test_direct_simkl_id_keeps_its_numbering_and_only_updates_successful_caches(self):
        user = {
            "uid": "canonical_user",
            "tracking_events_enabled": False,
            "simkl_access_token": "simkl",
            "anilist_token": "anilist",
            "mal_access_token": "mal",
        }
        app = create_app()
        metadata = {"episodeCount": 24, "episodes": {"5": {"seasonNumber": 3, "episodeNumber": 1}}}
        with (
            patch("app.routes.subtitles.resolve_install", return_value=InstallAccess(user)),
            patch("app.routes.subtitles.claim_scrobble", return_value="owner") as claim,
            patch("app.lib.id_resolver.resolve_simkl_to_kitsu", AsyncMock(return_value="11")),
            patch.object(progress_sync, "resolve", AsyncMock(return_value=("22", "33"))),
            patch("app.services.db.get_cached_ids", return_value={"simkl_id": "wrong"}),
            patch("app.routes.meta.fetch_anizp_metadata", AsyncMock(return_value=metadata)),
            patch.object(progress_sync, "sync_mal", AsyncMock(return_value=MALStatus.OK)) as mal,
            patch.object(progress_sync, "sync_anilist", AsyncMock(return_value=AniListStatus.NOT_LIST)) as anilist,
            patch.object(progress_sync, "sync_simkl", AsyncMock(return_value=SimklStatus.OK)) as simkl,
            patch("app.services.db.update_user_watchlist_cache_progress") as cache,
            patch("app.services.db.update_user_fields") as update,
            self.assertLogs("anisync.sync") as logs,
        ):
            response = await app.test_client().get("/manifest_alias/subtitles/series/simkl:44:2:5.json")
        self.assertEqual(await response.get_json(), {"subtitles": []})
        claim.assert_called_once_with("canonical_user", "simkl:44:2:5", 5)
        mal.assert_awaited_once_with(user, "22", 5, True)
        anilist.assert_awaited_once_with(user, "33", 5, True)
        simkl.assert_awaited_once_with(
            user, "11", "22", "33", 5, "series", True, simkl_id="44", season=2, total_episodes=24
        )
        cache.assert_called_once_with(
            user_id="canonical_user", episode=5, mal_id="22", anilist_id="33", simkl_id="44", trackers={"mal", "simkl"}
        )
        self.assertEqual(len(logs.records), 1)
        update.assert_called_once()
        uid, fields = update.call_args.args
        self.assertEqual(uid, "canonical_user")
        self.assertEqual(fields["last_sync.mal.last_ok_episode"], 5)
        self.assertEqual(fields["last_sync.anilist.reason"], "not on list and sync_unlisted off")
        self.assertNotIn("last_sync.anilist.last_ok_at", fields)

    async def test_explicit_season_fallback_and_attempt_excludes_disconnected(self):
        user = {
            "uid": "canonical_user",
            "simkl_access_token": "simkl",
            "mal_access_token": "mal",
            "mal_sync_progress": False,
        }
        with (
            patch.object(
                progress_sync,
                "sync_simkl",
                AsyncMock(
                    return_value=TrackerResult.from_status(SimklStatus.FAIL, reason="token expired", skipped=True)
                ),
            ) as simkl,
            patch("app.services.db.update_user_fields") as update,
            patch("app.services.db.update_user_watchlist_cache_progress") as cache,
        ):
            results = await progress_sync.sync_episode(
                user, progress_sync.ResolvedIds(None, None, None, "44"), 5, content_type="series", season=2
            )
        self.assertEqual(simkl.call_args.kwargs["season"], 2)
        self.assertEqual(results["simkl"].reason, "token expired")
        self.assertEqual(results["anilist"].reason, "not connected")
        self.assertEqual(results["mal"].reason, "sync off")
        cache.assert_not_called()
        update.assert_called_once()
        self.assertTrue(all(key.startswith("last_sync.simkl.") for key in update.call_args.args[1]))


class TestTrackerOutcomes(unittest.IsolatedAsyncioTestCase):
    async def test_anilist_cooldown_keeps_legacy_status(self):
        from app.services.anilist_service import sync_anilist, sync_anilist_result

        user = {"uid": "canonical_user", "anilist_token": "token"}
        with patch("app.services.db.is_anilist_in_cooldown", return_value=True):
            details = await sync_anilist_result(user, "33", 5, True)
            self.assertIs(await sync_anilist(user, "33", 5, True), AniListStatus.FAIL)
        self.assertEqual(details.status, "skipped")
        self.assertEqual(details.reason, "temporary auth cooldown")

    async def test_simkl_exposes_error_type_while_keeping_legacy_return(self):
        import httpx

        from app.api import simkl as api
        from app.services.simkl_service import sync_simkl, sync_simkl_result

        user = {"uid": "canonical_user", "simkl_access_token": "token"}
        client = MagicMock(post=AsyncMock(side_effect=httpx.ReadTimeout("private response details")))
        with patch.object(api, "get_client", return_value=client), self.assertLogs("anisync"):
            self.assertFalse(await api.sync_history("token", "11", None, None, 5, "series"))
            details = await sync_simkl_result(user, "11", None, None, 5, "series", True)
            self.assertIs(await sync_simkl(user, "11", None, None, 5, "series", True), SimklStatus.FAIL)
        self.assertEqual(details.status, "fail")
        self.assertEqual(details.reason, "error ReadTimeout")


class TestSimklSubtitleNumbering(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()

    def setUp(self):
        _rate_limit_buckets.clear()


    # ----------------------------------------------------------------------
    # 4. CLAIM 4: SIMKL MULTI-SEASON RESOLUTION
    # ----------------------------------------------------------------------
    async def test_subtitles_simkl_keeps_entry_season_and_episode(self):
        client = self.app.test_client()
        fake_user = {
            "uid": "test_user_simkl_sync",
            "tracking_events_enabled": False,
            "simkl_access_token": "valid_token",
            "simkl_enabled": True,
            "mal_enabled": False,
            "anilist_enabled": False,
        }

        # Mock AniZip response returning Season 3 Episode 1 for continuous episode 1
        anizp_mock = {
            "episodes": {
                "1": {
                    "seasonNumber": 3,
                    "episodeNumber": 1,
                    "absoluteEpisodeNumber": 38,
                }
            }
        }

        with patch("app.routes.install_access.lookup_user_key", return_value=(fake_user, "token")), \
             patch("app.services.progress_sync.resolve", new_callable=AsyncMock, return_value=("35760", "20958")), \
             patch("app.routes.subtitles.claim_scrobble", return_value="owner"), \
             patch("app.services.db.get_cached_ids", return_value={"simkl_id": "44"}), \
             patch("app.services.db.update_user_fields"), \
             patch("app.routes.meta.fetch_anizp_metadata", new_callable=AsyncMock, return_value=anizp_mock), \
             patch("app.services.progress_sync.sync_simkl", new_callable=AsyncMock) as mock_sync_simkl:

            mock_sync_simkl.return_value = MagicMock(name="OK")

            resp = await client.get("/test_user_simkl_sync/subtitles/series/kitsu:1234:1.json")
            self.assertEqual(resp.status_code, 200)

            # Simkl numbers each anime entry from its own season 1, so AniZip's TVDB season is not used
            # (sending "season 3" makes Simkl match nothing).
            mock_sync_simkl.assert_called_once()
            args, kwargs = mock_sync_simkl.call_args
            self.assertEqual(kwargs.get("season"), 1)
            self.assertEqual(args[4], 1)
