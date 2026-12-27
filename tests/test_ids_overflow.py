import tests  # noqa: F401  isort: skip

import logging
import unittest
from unittest.mock import patch

from app.factory import create_app
from app.services.db.ids import get_cached_ids, get_cached_ids_by_mal


class TestIdsOverflow(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.app = create_app()

    def test_get_cached_ids_huge_number_returns_none_without_exception(self):
        """Passing an integer > 2^63 - 1 must safely return None without raising BSON OverflowError."""
        huge_id = "9999999999999999999999999999999999999999"
        res = get_cached_ids(huge_id)
        self.assertIsNone(res)

        res_mal = get_cached_ids_by_mal(huge_id)
        self.assertIsNone(res_mal)

    async def test_meta_route_huge_id_returns_clean_empty_meta(self):
        """Requesting an oversized kitsu ID returns HTTP 200 with empty meta and no 500 error."""
        huge_id = "kitsu:9999999999999999999999999999999999999999"
        dummy_user = {"uid": "valid_user_1", "manifest_token": "valid_tok_1"}

        with patch("app.routes.install_access.lookup_user_key", return_value=(dummy_user, "token")):
            async with self.app.test_client() as tc:
                resp = await tc.get(f"/valid_tok_1/meta/series/{huge_id}.json")
                self.assertEqual(resp.status_code, 200)
                data = await resp.get_json()
                self.assertEqual(data, {"meta": {}})


if __name__ == "__main__":
    unittest.main()
