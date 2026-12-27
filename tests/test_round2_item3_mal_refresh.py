import tests  # noqa: F401  isort: skip

import unittest
from unittest.mock import patch, AsyncMock, MagicMock
from app.services.db.tokens import get_or_refresh_mal_token
from datetime import datetime, timedelta, UTC

class TestRound2Item3MalRefresh(unittest.IsolatedAsyncioTestCase):
    @patch("app.services.db.tokens.get_user")
    @patch("app.services.db.tokens._acquire_refresh_lease")
    @patch("app.services.db.tokens._release_refresh_lease")
    @patch("app.services.db.tokens.update_user_fields")
    @patch("app.api.mal.refresh_token", new_callable=AsyncMock)
    async def test_get_or_refresh_mal_token_force(
        self, mock_refresh_token, mock_update_user, mock_release_lease, mock_acquire_lease, mock_get_user
    ):
        now = datetime.now(UTC).replace(tzinfo=None)
        # Token is fresh (expires in 10 days)
        user = {
            "uid": "user123",
            "mal_access_token": "old_access",
            "mal_refresh_token": "old_refresh",
            "mal_expires_at": now + timedelta(days=10),
        }
        mock_get_user.return_value = user
        mock_acquire_lease.return_value = "owner"
        mock_refresh_token.return_value = {
            "access_token": "new_access",
            "refresh_token": "new_refresh",
            "expires_in": 2592000,
        }

        # With force=False, returns existing token without refreshing
        res_no_force = await get_or_refresh_mal_token("user123", force=False)
        self.assertEqual(res_no_force, "old_access")
        mock_refresh_token.assert_not_called()

        # With force=True, forces refresh via lease
        res_force = await get_or_refresh_mal_token("user123", force=True)
        self.assertEqual(res_force, "new_access")
        mock_refresh_token.assert_called_once_with("old_refresh")
        mock_acquire_lease.assert_called_once_with("user123", "mal")
        mock_release_lease.assert_called_once_with("user123", "mal", "owner")
        mock_update_user.assert_called_once()

if __name__ == "__main__":
    unittest.main()
