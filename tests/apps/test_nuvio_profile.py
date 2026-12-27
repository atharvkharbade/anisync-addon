import tests  # noqa: F401  isort: skip

import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from app.api import nuvio, stremio
from app.routes.ui import profile_sync
from app.services import nuvio_user_auth

REAL = nuvio.Profile("11111111-1111-1111-1111-111111111111", 1, "Main", False, False)


def grant(profile_id=nuvio.DEFAULT_PROFILE_ID, index=1):
    return {"_id": "nuvio_u", "link_id": "L", "profile_id": profile_id, "profile_index": index}


class TestLinkedProfile(unittest.TestCase):
    def test_default_link_adopts_first_created_profile(self):
        g, collection = grant(), MagicMock()
        with patch.object(nuvio_user_auth, "grants", return_value=collection), \
                patch.object(nuvio_user_auth, "expire") as expire:
            self.assertEqual(nuvio_user_auth.linked_profile([REAL], g), REAL)
        collection.update_one.assert_called_once_with(
            {"_id": "nuvio_u", "link_id": "L", "profile_id": "default"}, {"$set": {"profile_id": REAL.id}},
        )
        self.assertEqual(g["profile_id"], REAL.id)
        expire.assert_not_called()

    def test_default_link_without_profiles_is_unchanged(self):
        default = nuvio.Profile(nuvio.DEFAULT_PROFILE_ID, 1, "Default", False, False)
        collection = MagicMock()
        with patch.object(nuvio_user_auth, "grants", return_value=collection):
            self.assertEqual(nuvio_user_auth.linked_profile([default], grant()), default)
        collection.update_one.assert_not_called()

    def test_locked_first_profile_and_replaced_profile_still_expire(self):
        locked = nuvio.Profile(REAL.id, 1, "Main", False, True)
        for profiles, g in (([locked], grant()), ([REAL], grant("22222222-2222-2222-2222-222222222222"))):
            with patch.object(nuvio_user_auth, "grants", return_value=MagicMock()), \
                    patch.object(nuvio_user_auth, "expire") as expire, self.assertRaises(nuvio.ProfileUnavailable):
                nuvio_user_auth.linked_profile(profiles, g)
            expire.assert_called_once()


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
