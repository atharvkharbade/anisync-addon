import tests  # noqa: F401  isort: skip

import unittest
from unittest.mock import patch

from quart import request

from app.factory import create_app
from app.routes.domain import redirect_legacy_browser
from config import Config


class DomainMove(unittest.IsolatedAsyncioTestCase):
    async def test_classification_and_redirects(self):
        app = create_app()
        with patch.multiple(Config, PROTOCOL="https", REDIRECT_URL="anisync.moe", ADDON_LEGACY_HOSTS=("old.example",)):
            client = app.test_client()
            old = {"Host": "old.example:443"}
            async with app.test_request_context("/some-token/configure?next=%2Fhome", headers=old):
                request.scope["raw_path"] = b"/some%2Dtoken/configure"
                response = await redirect_legacy_browser()
                self.assertEqual(response.status_code, 308)
                self.assertEqual(response.headers["Location"], "https://anisync.moe/some%2Dtoken/configure?next=%2Fhome")
            for path in ("/manifest.json", "/catalog/anime/default.json", "/meta/anime/default.json", "/logo.png"):
                response = await client.get(path, headers=old)
                self.assertEqual(response.status_code, 200, path)
            response = await client.post("/configure", headers=old, form={"manifest_token": "secret"})
            self.assertEqual(response.status_code, 400)
            self.assertNotIn("Location", response.headers)
            self.assertEqual((await client.head("/privacy.json", headers=old)).status_code, 308)
            self.assertEqual((await client.get("/privacy", headers={"Host": "local.example"})).status_code, 200)

    async def test_legacy_callback_restarts_without_forwarding_code(self):
        with patch.multiple(Config, PROTOCOL="https", REDIRECT_URL="anisync.moe", ADDON_LEGACY_HOSTS=("old.example",)):
            client = create_app().test_client()
            for method, path in (
                ("GET", "/callback"), ("GET", "/simkl-callback"), ("GET", "/anilist-callback"), ("POST", "/anilist-save"),
            ):
                response = await client.open(path + "?code=secret", method=method, headers={"Host": "old.example"})
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.headers["Cache-Control"], "no-store")
                self.assertNotIn("Location", response.headers)
                self.assertNotIn("secret", await response.get_data(as_text=True))
