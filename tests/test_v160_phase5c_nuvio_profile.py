import tests  # noqa: F401  isort: skip

import unittest
from unittest.mock import MagicMock, patch

from app.api import nuvio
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
