import tests  # noqa: F401  isort: skip

import asyncio
from datetime import UTC, datetime, timedelta
import unittest
from unittest.mock import AsyncMock, patch

from app.services.db.tokens import get_or_refresh_mal_token


class TestTokensConcurrency(unittest.IsolatedAsyncioTestCase):
    async def test_concurrent_mal_refresh_single_execution(self):
        """Simultaneous calls with manifest token and canonical uid lock on canonical uid and refresh only once."""
        user = {
            "uid": "canonical_mal_123",
            "manifest_token": "manifest_tok_abc",
            "mal_access_token": "old_access_token",
            "mal_refresh_token": "single_use_refresh_token",
            "mal_expires_at": datetime.now(UTC).replace(tzinfo=None) + timedelta(minutes=30),  # near expiry (< 2 hours)
            "mal_enabled": True,
        }

        mock_refresh_token = AsyncMock(
            return_value={
                "access_token": "new_refreshed_access_token",
                "refresh_token": "new_refreshed_refresh_token",
                "expires_in": 3600 * 24 * 30,
            }
        )

        def mock_get_user(u_id):
            if u_id in ("canonical_mal_123", "manifest_tok_abc"):
                return dict(user)
            return None

        def mock_update_user_fields(u_id, set_fields=None, unset_fields=None, expected=None):
            if set_fields:
                user.update(set_fields)
            if unset_fields:
                for f in unset_fields:
                    user.pop(f, None)
            return True

        with (
            patch("app.services.db.tokens.get_user", side_effect=mock_get_user),
            patch("app.services.db.tokens.update_user_fields", side_effect=mock_update_user_fields),
            patch("app.api.mal.refresh_token", mock_refresh_token),
        ):
            # Fire both concurrently: one with manifest token, one with canonical uid
            res1, res2 = await asyncio.gather(
                get_or_refresh_mal_token("manifest_tok_abc"),
                get_or_refresh_mal_token("canonical_mal_123"),
            )

            # Both callers must receive the new refreshed access token
            self.assertEqual(res1, "new_refreshed_access_token")
            self.assertEqual(res2, "new_refreshed_access_token")

            # Upstream refresh must be invoked EXACTLY once
            self.assertEqual(mock_refresh_token.await_count, 1)


if __name__ == "__main__":
    unittest.main()
