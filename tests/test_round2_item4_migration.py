import tests  # noqa: F401  isort: skip

import secrets
import unittest

from app.routes.auth.helpers import resolve_or_create_user
from app.services.db.connection import users_collection


class TestPrefixedAccountSignIn(unittest.TestCase):
    """Prefixed legacy accounts (al_/simkl_) keep their exact uid and data when the tracker signs in."""

    def setUp(self):
        self.num = str(900000000 + secrets.randbelow(99999999))
        self.uids = [f"simkl_{self.num}", f"al_{self.num}", self.num]

    def tearDown(self):
        users_collection.delete_many({"uid": {"$in": self.uids}})

    def _sign_in(self, provider):
        session = {}
        with resolve_or_create_user(session, {"target_uid": None, "intent": "signin"}, provider, self.num) as (uid, user):
            pass
        return session, uid, user

    def test_prefixed_simkl_account_keeps_exact_uid_and_data(self):
        legacy = f"simkl_{self.num}"
        users_collection.insert_one({"uid": legacy, "simkl_id": self.num, "simkl_access_token": "tok", "hide_nsfw": False})
        session, uid, user = self._sign_in("simkl")
        self.assertEqual(uid, legacy)
        self.assertEqual(session["user"]["uid"], legacy)
        doc = users_collection.find_one({"uid": legacy})
        self.assertEqual((doc["simkl_access_token"], doc["hide_nsfw"]), ("tok", False))
        self.assertEqual(user["simkl_access_token"], "tok")
        self.assertIsNone(users_collection.find_one({"uid": self.num}))

    def test_prefixed_anilist_account_keeps_exact_uid(self):
        legacy = f"al_{self.num}"
        users_collection.insert_one({"uid": legacy, "anilist_id": self.num, "anilist_token": "tok"})
        _, uid, _ = self._sign_in("anilist")
        self.assertEqual(uid, legacy)
        self.assertEqual(users_collection.count_documents({"uid": {"$in": self.uids}}), 1)


if __name__ == "__main__":
    unittest.main()
