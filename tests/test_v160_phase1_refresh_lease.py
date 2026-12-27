import tests  # noqa: F401  isort: skip

import unittest
from unittest.mock import patch

from app.services.db import tokens


class TestRefreshLease(unittest.IsolatedAsyncioTestCase):
    def test_release_filters_by_owner_and_unsets_both_fields(self):
        with patch.object(tokens, "users_collection") as users:
            users.update_one.return_value.matched_count = 1
            owner = tokens._acquire_refresh_lease("uid", "simkl")
            self.assertIsNotNone(owner)
            self.assertEqual(users.update_one.call_args.args[1]["$set"]["simkl_refresh_lock_owner"], owner)
            tokens._release_refresh_lease("uid", "simkl", owner)
            users.update_one.assert_called_with(
                {"uid": "uid", "simkl_refresh_lock_owner": owner},
                {"$unset": {"simkl_refresh_lock_until": "", "simkl_refresh_lock_owner": ""}},
            )

    async def test_wait_accepts_simkl_access_token_change(self):
        current = {"simkl_access_token": "rotated", "simkl_refresh_token": "stable"}
        with patch.object(tokens, "get_user", return_value=current):
            result = await tokens._wait_for_other_refresh(
                "uid",
                "simkl",
                lambda doc: doc.get("simkl_access_token") != "old",
                lambda doc: doc and doc.get("simkl_access_token"),
            )
        self.assertEqual(result, "rotated")
