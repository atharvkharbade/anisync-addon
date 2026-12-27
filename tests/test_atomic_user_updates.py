import tests  # noqa: F401  isort: skip

import unittest
from unittest.mock import MagicMock, patch

from app.services.db.tokens import handle_invalid_anilist_token, reset_anilist_error_counter
from app.services.db.users import update_user_fields


class TestAtomicUserUpdates(unittest.TestCase):
    def test_update_user_fields_query_structure(self):
        """update_user_fields must issue update_one with atomic $set and $unset."""
        mock_col = MagicMock()
        mock_col.update_one.return_value.acknowledged = True

        with patch("app.services.db.users.users_collection", mock_col):
            success = update_user_fields(
                "user_123",
                set_fields={"mal_access_token": "new_tok", "count": 0},
                unset_fields=["mal_token_expired", "mal_last_auth_error_at"],
            )
            self.assertTrue(success)
            mock_col.update_one.assert_called_once_with(
                {"uid": "user_123"},
                {
                    "$set": {"mal_access_token": "new_tok", "count": 0},
                    "$unset": {"mal_token_expired": "", "mal_last_auth_error_at": ""},
                },
            )

    def test_atomic_update_preserves_concurrent_mal_token(self):
        """Simulate concurrent writers: MAL token update via update_user_fields survives an AniList error counter update."""
        db_user = {
            "uid": "test_user_race",
            "mal_access_token": "old_mal_tok",
            "anilist_token": "al_tok",
            "anilist_consecutive_auth_errors": 1,
            "anilist_last_auth_error_at": 12345.0,
        }

        def mock_find_one(query, *args, **kwargs):
            if query.get("uid") == "test_user_race":
                return dict(db_user)
            return None

        def mock_update_one(query, update, *args, **kwargs):
            if query.get("uid") == "test_user_race":
                if "$set" in update:
                    db_user.update(update["$set"])
                if "$unset" in update:
                    for k in update["$unset"]:
                        db_user.pop(k, None)
            res = MagicMock()
            res.acknowledged = True
            return res

        with (
            patch("app.services.db.users.users_collection.find_one", side_effect=mock_find_one),
            patch("app.services.db.users.users_collection.update_one", side_effect=mock_update_one),
        ):
            # 1. Update MAL token atomically in database
            update_user_fields("test_user_race", set_fields={"mal_access_token": "NEW_SURVIVING_TOKEN"})
            self.assertEqual(db_user["mal_access_token"], "NEW_SURVIVING_TOKEN")

            # 2. AniList error counter runs
            reset_anilist_error_counter("test_user_race")

            # 3. Verified: MAL token is preserved and NOT overwritten!
            self.assertEqual(db_user["mal_access_token"], "NEW_SURVIVING_TOKEN")
            self.assertEqual(db_user["anilist_consecutive_auth_errors"], 0)
            self.assertNotIn("anilist_last_auth_error_at", db_user)


if __name__ == "__main__":
    unittest.main()
