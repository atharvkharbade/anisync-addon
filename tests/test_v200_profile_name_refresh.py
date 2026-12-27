import tests  # noqa: F401  isort: skip

import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from app.api import nuvio, stremio
from app.routes.ui import profile_sync


class FakeCol:
    def __init__(self, doc):
        self.doc, self.updates = doc, []

    def find_one(self, query, *_):
        return self.doc

    def update_one(self, match, update):
        self.updates.append((match, update))


def run(cols, stremio_profiles=None, nuvio_profiles=None, stremio_error=None):
    get_user = AsyncMock(side_effect=stremio_error) if stremio_error else AsyncMock(return_value={})
    with patch("app.services.db.playback_grants.grants", side_effect=lambda p: cols[p]), \
         patch.object(stremio, "get_user", get_user), \
         patch.object(stremio, "profiles", MagicMock(return_value=stremio_profiles or [])), \
         patch("app.services.nuvio_user_auth.with_access", AsyncMock(return_value=nuvio_profiles or [])):
        return asyncio.run(profile_sync._refresh_playback_profile_names("u1"))


class ProfileNameRefreshTests(unittest.TestCase):
    def test_renamed_profiles_update_stored_names(self):
        cols = {
            "stremio": FakeCol({"_id": "u1", "link_id": "s", "auth_key": "k", "profile_id": "p2", "profile_name": "Old"}),
            "nuvio": FakeCol({"_id": "u1", "link_id": "n", "account_id": "a", "profile_id": "x", "profile_index": 2,
                              "profile_name": "Old"}),
        }
        checked = run(cols,
                      [stremio.Profile("p1", "Main", False, True, True), stremio.Profile("p2", "Kids", False, False, False)],
                      [nuvio.Profile("y", 1, "First", False, False), nuvio.Profile("x", 2, "Renamed", False, True)])
        self.assertTrue(checked)
        self.assertEqual(cols["stremio"].updates[0][1], {"$set": {"profile_name": "Kids"}})
        self.assertEqual(cols["stremio"].updates[0][0]["auth_key"], "k")
        self.assertEqual(cols["nuvio"].updates[0][1], {"$set": {"profile_name": "Renamed"}})

    def test_primary_profile_and_unchanged_name_write_nothing(self):
        cols = {"stremio": FakeCol({"_id": "u1", "link_id": "s", "auth_key": "k", "profile_id": None, "profile_name": "Main"}),
                "nuvio": FakeCol(None)}
        self.assertTrue(run(cols, [stremio.Profile("p1", "Main", False, True, True)]))
        self.assertEqual(cols["stremio"].updates, [])

    def test_nuvio_slot_with_a_different_profile_is_left_alone(self):
        cols = {"stremio": FakeCol(None),
                "nuvio": FakeCol({"_id": "u1", "link_id": "n", "account_id": "a", "profile_id": "x", "profile_index": 2,
                                  "profile_name": "Old"})}
        run(cols, nuvio_profiles=[nuvio.Profile("other", 2, "New person", False, False)])
        self.assertEqual(cols["nuvio"].updates, [])

    def test_provider_errors_are_skipped(self):
        cols = {"stremio": FakeCol({"_id": "u1", "link_id": "s", "auth_key": "k", "profile_name": "Old"}),
                "nuvio": FakeCol(None)}
        self.assertFalse(run(cols, stremio_error=stremio.InvalidKey()))
        self.assertEqual(cols["stremio"].updates, [])


if __name__ == "__main__":
    unittest.main()
