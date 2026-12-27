import tests  # noqa: F401  isort: skip

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.factory import create_app
from app.routes.meta import handle_meta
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


class TestZeroIds(unittest.IsolatedAsyncioTestCase):

    async def test_zero_and_non_ascii_ids_short_circuit_without_resolvers(self):
        app = create_app()
        access = SimpleNamespace(
            legacy=False,
            notice_only=False,
            has_notice=False,
            user={"uid": "u1", "manifest_token": "tok", "hide_nsfw": True},
        )
        with (
            patch("app.routes.meta.resolve_install", return_value=access),
            patch("app.routes.meta.resolve_mal_to_kitsu", new=AsyncMock()) as r_mal,
            patch("app.routes.meta.resolve_anilist_to_kitsu", new=AsyncMock()) as r_al,
            patch("app.routes.meta.resolve_simkl_to_kitsu", new=AsyncMock()) as r_simkl,
            patch("app.routes.meta.resolve", new=AsyncMock(return_value=(None, None))) as r_kitsu,
        ):
            for bad_id in ("anilist:0", "mal:00", "kitsu:0", "mal:\u00b2"):
                async with app.test_request_context(f"/tok/meta/series/{bad_id}.json"):
                    resp = await handle_meta("tok", "series", bad_id)
                    self.assertEqual(await resp.get_json(), {"meta": {}})
            r_mal.assert_not_called()
            r_al.assert_not_called()
            r_simkl.assert_not_called()
            r_kitsu.assert_not_called()

            # Valid kitsu:1 still reaches resolve()
            with (
                patch("app.routes.meta.fetch_anizp_metadata", new=AsyncMock(return_value={})),
                patch("app.routes.meta.fetch_kitsu_meta", new=AsyncMock(return_value=None)),
            ):
                async with app.test_request_context("/tok/meta/series/kitsu:1.json"):
                    await handle_meta("tok", "series", "kitsu:1")
            r_kitsu.assert_called_once_with("1")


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
