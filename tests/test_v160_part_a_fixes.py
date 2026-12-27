import tests  # noqa: F401  isort: skip

import datetime
import os
import sys
import types
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import mongomock

sys.modules.setdefault("google_play_scraper", types.ModuleType("google_play_scraper"))

from app.api import stremio
from app.services import playback_events, stremio_renewal, watched_push


class TestPartAFixes(unittest.IsolatedAsyncioTestCase):
    async def _run_invalid_key_case(self, sync_side_effect, renewal_return):
        db = mongomock.MongoClient().test
        grants_col = db.get_collection("stremio_grants")
        grant = {
            "_id": "stremio_u1",
            "link_id": "l1",
            "account_id": "acc1",
            "auth_key": "bad-key",
            "watched_consent": True,
            "watched_sync_enabled": True,
            "watched_due_at": datetime.datetime.now(datetime.UTC) - datetime.timedelta(minutes=1),
            "watched_request": "req1",
        }
        grants_col.insert_one(grant)

        with (
            patch.object(watched_push, "grants", return_value=grants_col),
            patch.object(watched_push, "renew_write_lease", return_value=True),
            patch.object(watched_push, "_sync", AsyncMock(side_effect=sync_side_effect)),
            patch.object(watched_push, "expire") as expire_mock,
            patch.object(watched_push, "account_lock", return_value=MagicMock(__enter__=MagicMock(), __exit__=MagicMock(return_value=False))),
            patch.object(stremio_renewal, "renew_stremio_session", AsyncMock(return_value=renewal_return)),
        ):
            await watched_push._run_claimed("stremio_u1", "stremio", "k", "owner")

        saved = grants_col.find_one({"_id": "stremio_u1"})
        expire_mock.assert_called_once()
        self.assertEqual(saved["watched_sync_status"], "failed")
        self.assertNotIn("watched_bypass", saved)
        self.assertNotIn("watched_due_at", saved)

    async def test_a1_invalid_key_expires_even_when_sync_already_set_retry(self):
        async def fail_first(_provider, _grant, _mode, result, _before_write, **_kwargs):
            result.retry = True
            result.reasons.add("metadata_pending")
            raise stremio.InvalidKey()

        await self._run_invalid_key_case(fail_first, None)

        calls = 0

        async def fail_both(_provider, _grant, _mode, result, _before_write, **_kwargs):
            nonlocal calls
            calls += 1
            result.retry = True
            result.reasons.add("metadata_pending")
            raise stremio.InvalidKey()

        await self._run_invalid_key_case(fail_both, "new-key")
        self.assertEqual(calls, 2)

    def test_a2_animeschedule_hiatus_and_delayed_episodes(self):
        ids = types.SimpleNamespace(kitsu_id="1", mal_id="62484", anilist_id=None, simkl_id=None)
        now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
        week = datetime.timedelta(days=7)

        def fake_db(schedule):
            collections = {
                "anilist_airing_cache": MagicMock(find_one=MagicMock(return_value=None)),
                "animeschedule_episodes": MagicMock(find=MagicMock(return_value=schedule)),
            }
            return MagicMock(get_collection=lambda name: collections[name])

        # Only upcoming ep 13 in DB -> cap 12
        with patch("app.services.db.db", fake_db([{"episode": 13, "at": now + week, "kind": "time"}])):
            self.assertEqual(playback_events._aired_episode_cap(ids), 12)

        # Aired 1-5, delayed 6 (at in past, until in future or missing), upcoming 7 -> cap 5
        for until in (now + datetime.timedelta(days=2), None):
            rows = [
                *({"episode": ep, "at": now - week, "kind": "time"} for ep in range(1, 6)),
                {"episode": 6, "at": now - datetime.timedelta(hours=3), "kind": "delayed", "until": until},
                {"episode": 7, "at": now + week, "kind": "time"},
            ]
            with patch("app.services.db.db", fake_db(rows)):
                self.assertEqual(playback_events._aired_episode_cap(ids), 5)

        # Same, but ep 6's until has passed and no time row -> cap 6 (min_upcoming 7)
        expired_delay = [
            *({"episode": ep, "at": now - week, "kind": "time"} for ep in range(1, 6)),
            {"episode": 6, "at": now - week, "kind": "delayed", "until": now - datetime.timedelta(hours=1)},
            {"episode": 7, "at": now + week, "kind": "time"},
        ]
        with patch("app.services.db.db", fake_db(expired_delay)):
            self.assertEqual(playback_events._aired_episode_cap(ids), 6)

        # Normal aired 1-9 and upcoming 10 -> 9
        normal = [
            *({"episode": ep, "at": now - week, "kind": "time"} for ep in range(1, 10)),
            {"episode": 10, "at": now + week, "kind": "time"},
        ]
        with patch("app.services.db.db", fake_db(normal)):
            self.assertEqual(playback_events._aired_episode_cap(ids), 9)

    def test_a3_anilist_stale_airing_at_uses_episode_cap(self):
        ids = types.SimpleNamespace(kitsu_id="1", mal_id=None, anilist_id="198727", simkl_id=None)
        now_epoch = int(datetime.datetime.now(datetime.UTC).timestamp())

        def fake_db(next_ep):
            collections = {
                "anilist_airing_cache": MagicMock(find_one=MagicMock(return_value={"status": "RELEASING", "nextAiringEpisode": next_ep})),
                "animeschedule_episodes": MagicMock(find=MagicMock(return_value=[])),
            }
            return MagicMock(get_collection=lambda name: collections[name])

        with patch("app.services.db.db", fake_db({"episode": 11, "airingAt": now_epoch - 60})):
            self.assertEqual(playback_events._aired_episode_cap(ids), 11)
        with patch("app.services.db.db", fake_db({"episode": 11, "airingAt": now_epoch + 3600})):
            self.assertEqual(playback_events._aired_episode_cap(ids), 10)
        with patch("app.services.db.db", fake_db({"episode": 11})):
            self.assertEqual(playback_events._aired_episode_cap(ids), 10)


if __name__ == "__main__":
    unittest.main()
