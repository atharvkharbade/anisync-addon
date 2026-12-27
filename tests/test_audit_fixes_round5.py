import tests  # noqa: F401  isort: skip

import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from app.factory import create_app
from app.routes.utils import _rate_limit_buckets, is_valid_user_id


class TestAuditFixesRound5(unittest.IsolatedAsyncioTestCase):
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

    # Mongo debounce claim, expiration and release are covered in test_v160_phase1_progress_sync.

    # ----------------------------------------------------------------------
    # 3. CLAIM 3: USER ID VALIDATION RESTORED TO {3, 64}
    # ----------------------------------------------------------------------
    def test_user_id_validation_length_boundaries(self):
        self.assertTrue(is_valid_user_id("123"))
        self.assertTrue(is_valid_user_id("al_123"))
        self.assertTrue(is_valid_user_id("guest_abcdef0123456789"))
        self.assertTrue(is_valid_user_id("a" * 64))

        # 1 and 2 chars rejected
        self.assertFalse(is_valid_user_id("1"))
        self.assertFalse(is_valid_user_id("42"))
        self.assertFalse(is_valid_user_id("ab"))
        self.assertFalse(is_valid_user_id(""))
        self.assertFalse(is_valid_user_id("a" * 65))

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


if __name__ == "__main__":
    unittest.main()
