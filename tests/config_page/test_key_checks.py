import tests  # noqa: F401  isort: skip

import unittest

from app.factory import create_app


class TestBadKeyRequests(unittest.IsolatedAsyncioTestCase):

    async def test_key_validation_endpoints_return_400_on_bad_json(self):
        app = create_app()
        endpoints = (
            "/gemini/validation",
            "/deepseek/validation",
            "/rpdb/validation",
            "/top_poster/validation",
            "/fanart/validation",
        )
        bad_bodies = (
            {"api_key": None},
            {"api_key": 123},
            {"api_key": ["x"]},
            ["non-object"],
        )
        async with app.test_client() as tc:
            for ep in endpoints:
                for body in bad_bodies:
                    with self.subTest(endpoint=ep, body=body):
                        resp = await tc.post(ep, json=body)
                        self.assertEqual(resp.status_code, 400)
                        payload = await resp.get_json()
                        self.assertEqual(payload, {"status": "error", "message": "Key cannot be empty"})


_nuvio_snapshot_patches = []


def setUpModule():
    # Nuvio sync tests run without the saved watched-history copy (it lives in the database).
    from unittest.mock import patch as _patch

    for target, new in (
        ("app.services.nuvio_watched_push._load_snapshot", lambda *_a, **_k: None),
        ("app.services.nuvio_watched_push._save_snapshot", lambda *_a, **_k: None),
    ):
        patcher = _patch(target, new)
        patcher.start()
        _nuvio_snapshot_patches.append(patcher)


def tearDownModule():
    while _nuvio_snapshot_patches:
        _nuvio_snapshot_patches.pop().stop()
