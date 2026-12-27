import tests  # noqa: F401  isort: skip

import json
import unittest
from unittest.mock import patch

from app.factory import create_app
from app.routes.manifest import user_manifest

app = create_app()


class TestRowShapes(unittest.IsolatedAsyncioTestCase):

    @patch("app.routes.install_access.lookup_user_key")
    async def test_manifest_reads_catalog_configs_shape(self, mock_user):
        """Manifest reads shape from catalog_configs."""
        mock_user.return_value = ({
            "uid": "10000001",
            "enable_discovery_catalogs": True,
            "catalogs": ["anisync_trending", "anisync_highest_rated"],
            "catalog_configs": {
                "anisync_trending": {"shape": "landscape"},
                "anisync_highest_rated": {"shape": "poster"},
            },
            "catalog_shapes": {},  # Empty legacy dict
        }, "token")
        async with app.test_request_context("/10000001/manifest.json"):
            resp = await user_manifest("10000001")
            self.assertEqual(resp.status_code, 200)
            manifest = json.loads((await resp.get_data()).decode("utf-8"))
        catalogs = {c["id"]: c for c in manifest.get("catalogs", [])}
        
        self.assertIn("anisync_trending", catalogs)
        self.assertEqual(catalogs["anisync_trending"]["posterShape"], "landscape")
        self.assertIn("anisync_highest_rated", catalogs)
        self.assertEqual(catalogs["anisync_highest_rated"]["posterShape"], "poster")
