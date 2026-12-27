import tests  # noqa: F401  isort: skip

import unittest
from unittest.mock import Mock, patch

from app.routes.auth import playback
from app.services.db import playback_grants


class TestMessage(unittest.IsolatedAsyncioTestCase):
    def test_bind_tells_a_wrong_login_from_other_conflicts(self):
        grants = Mock()
        for owned in (None, {"_id": "other", "login_enabled": True}, {"_id": "me", "login_enabled": False}):
            grants.find_one.return_value = owned
            with patch.object(playback_grants, "grants", return_value=grants), \
                 self.assertRaises(playback_grants.LoginNotConnected):
                playback_grants.bind("nuvio", "id", {}, None, None, expected_signin_uid="me")
        grants.find_one.return_value = {"_id": "other", "login_enabled": True}
        with patch.object(playback_grants, "grants", return_value=grants), \
             self.assertRaises(playback_grants.LinkConflict) as caught:
            playback_grants.bind("nuvio", "id", {}, "me", None)
        self.assertNotIsInstance(caught.exception, playback_grants.LoginNotConnected)

    def test_responses(self):
        body, status, _ = playback.connect_error(playback_grants.LoginNotConnected(), "Nuvio profile")
        self.assertEqual(status, 409)
        self.assertEqual(body["error"], "This Nuvio profile isn't connected to this AniSync account. "
                         "Choose the Nuvio profile you connected, or sign in another way.")
        body, status, _ = playback.connect_error(playback_grants.LinkConflict(), "Nuvio profile")
        self.assertEqual((status, body["error"]), (409, playback.FAILURE))
