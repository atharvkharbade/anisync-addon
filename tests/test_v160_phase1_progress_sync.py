import tests  # noqa: F401  isort: skip

import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

from pymongo.errors import DuplicateKeyError, PyMongoError

from tests.phase6a_test_support import isolated_configure_save

from app.factory import create_app
from app.routes.install_access import InstallAccess
from app.services import progress_sync
from app.services.anilist_service import UpdateStatus as AniListStatus
from app.services.db import scrobble_debounce
from app.services.mal_service import UpdateStatus as MALStatus
from app.services.simkl_service import UpdateStatus as SimklStatus
from app.services.sync_result import TrackerResult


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


class TestConfigureSaveProtection(unittest.IsolatedAsyncioTestCase):
    async def test_save_preserves_last_sync_and_both_lease_fields(self):
        from app.routes.ui.config_form import handle_configure_form

        user = {"uid": "canonical_user", "last_sync": {}, "mal_refresh_lock_owner": "old"}
        latest = {
            "last_sync": {"mal": {"status": "ok", "episode": 5}},
            "mal_refresh_lock_until": 100,
            "mal_refresh_lock_owner": "new",
        }
        with isolated_configure_save(user) as collection:
            collection.document.update(latest)
            await handle_configure_form(user, {"hide_nsfw": "false"})
        for field, value in latest.items():
            self.assertNotIn(field, collection.writes[0][1]["$set"])
            self.assertEqual(user[field], value)
