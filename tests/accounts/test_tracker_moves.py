import tests  # noqa: F401  isort: skip

import unittest

from app.routes.auth import helpers, tracker_transfers
from tests.accounts.test_tracker_claims import TestTrackerClaims, X, Y


class TestTrackerMove(unittest.TestCase):
    def test_choices_move_with_the_tracker(self):
        user = {"uid": "1", "mal_id": "27", "mal_access_token": "t"}
        fields = tracker_transfers._move_fields(user, "mal", "27")
        self.assertEqual((fields["mal_enabled"], fields["mal_sync_progress"]), (True, True))
        fields = tracker_transfers._move_fields({**user, "mal_enabled": False, "mal_sync_progress": False}, "mal", "27")
        self.assertEqual((fields["mal_enabled"], fields["mal_sync_progress"]), (False, False))

    def test_accounts_named_after_a_tracker_keep_it(self):
        self.assertTrue(helpers.made_with({"uid": "al_18"}, "anilist"))
        self.assertTrue(helpers.made_with({"uid": "simkl_5"}, "simkl"))
        for uid, provider in (("al_18", "mal"), ("al_18", "kitsu"), ("18", "anilist")):
            self.assertFalse(helpers.made_with({"uid": uid}, provider))


class TestMovePanel(TestTrackerClaims):
    """Only the tests below; the inherited ones run in their own module."""

    async def test_moved_tracker_follows_the_other_accounts_choice(self):
        for source, target, expected in (
            ({}, {"mal_enabled": False, "mal_sync_progress": False}, (True, True)),
            ({"mal_enabled": True, "mal_sync_progress": False}, {"mal_enabled": False}, (True, False)),
            ({"mal_enabled": False, "mal_token_expired": True}, {}, (True, True)),
        ):
            for action, login in (("move", {"simkl_id": "55", "simkl_access_token": "s"}), ("keep", {})):
                with self.subTest(action=action, source=source):
                    self.patches.close()
                    self.setUp()
                    self.users.update_one({"uid": X}, {"$set": {**source, **login}})
                    if target:
                        self.users.update_one({"uid": Y}, {"$set": target})
                    await self.collision()
                    await self.submit(action)
                    user = self.users.find_one({"uid": Y})
                    self.assertEqual(user["mal_access_token"], "fresh-access")
                    self.assertEqual((user["mal_enabled"], user["mal_sync_progress"]), expected)


for name in dir(TestTrackerClaims):
    if name.startswith("test"):
        setattr(TestMovePanel, name, None)


del TestTrackerClaims
