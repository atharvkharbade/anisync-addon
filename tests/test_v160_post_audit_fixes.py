import tests  # noqa: F401  isort: skip

import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import mongomock

from app.api import nuvio, stremio
from app.services import addon_order, tmdb_credits
from app.services.recommendations import cache as rec_cache
from app.services.recommendations import playback_history



async def add_person_ids(meta, kitsu_id, is_movie, wait):
    extras = meta.get("app_extras")
    if not tmdb_credits.has_credentials() or not isinstance(extras, dict) or not any(extras.get(f) for f in tmdb_credits.PEOPLE_FIELDS):
        return True
    people, ok = await tmdb_credits.fetch_person_ids(kitsu_id, is_movie, wait)
    if people:
        tmdb_credits.apply_person_ids(meta, people)
    return ok

class AddonOrderFixTests(unittest.IsolatedAsyncioTestCase):
    def test_meta_rules_ignores_malformed_non_list_fields(self):
        # String idPrefixes must not iterate character-by-character ("m" matching "mal:1").
        self.assertEqual(
            addon_order.meta_rules({"resources": ["meta"], "types": ["series"], "idPrefixes": "imdb"}),
            [{"types": ["series"], "idPrefixes": None}],
        )
        # Non-list resources or types must not raise TypeError.
        self.assertEqual(addon_order.meta_rules({"resources": 123, "types": True}), [])
        self.assertEqual(
            addon_order.meta_rules({"resources": ["meta"], "types": 42, "idPrefixes": ["kitsu:"]}),
            [{"types": [], "idPrefixes": ["kitsu:"]}],
        )

    async def test_with_stremio_key_expires_if_renewed_key_is_also_invalid(self):
        grant = {"_id": "u1", "auth_key": "old"}
        op = AsyncMock(side_effect=[stremio.InvalidKey("old"), stremio.InvalidKey("new")])
        with (
            patch("app.services.stremio_renewal.renew_stremio_session", AsyncMock(return_value="new")),
            patch("app.services.db.playback_grants.expire") as expire_mock,
        ):
            result = await addon_order._with_stremio_key(grant, op)
        self.assertEqual(result, "expired")
        expire_mock.assert_called_once_with("stremio", grant)

    async def test_nuvio_make_room_at_top_handles_negative_sort_orders(self):
        rows = [
            {"id": "a", "sort_order": -2},
            {"id": "b", "sort_order": -1},
            {"id": "c", "sort_order": 0},
        ]
        with patch.object(addon_order.nuvio, "set_addon_order", AsyncMock()) as setter:
            pos = await addon_order.nuvio_make_room_at_top("tok", rows)
        self.assertEqual(pos, 0)
        # Shift by 1 - (-2) = +3 in descending order so 0 is strictly above all existing rows.
        self.assertEqual(
            [call.args[1:] for call in setter.await_args_list],
            [("c", 3), ("b", 2), ("a", 1)],
        )

    async def test_nuvio_move_shifts_downward_before_moving_anisync_up(self):
        rows = [
            {"id": "a", "url": "catalog", "sort_order": 0},
            {"id": "b", "url": "t-streams", "sort_order": 1},
            {"id": "c", "url": "u-streams", "sort_order": 2},
            {"id": "d", "url": "anisync", "sort_order": 3},
        ]
        with (
            patch.object(addon_order, "nuvio_rows", AsyncMock(return_value=rows)),
            patch.object(addon_order, "owns_manifest_url", side_effect=lambda url, _u: url == "anisync"),
            patch.object(addon_order.nuvio, "set_addon_order", AsyncMock()) as setter,
        ):
            res = await addon_order.nuvio_move("tok", {}, {}, "t-streams")
        self.assertEqual(res, "moved")
        # c: 2->3, then b: 1->2, then d: 3->1 (no two rows collide mid-way).
        self.assertEqual(
            [call.args[1:] for call in setter.await_args_list],
            [("c", 3), ("b", 2), ("d", 1)],
        )

    async def test_nuvio_effective_profile_resolves_inheriting_secondary(self):
        primary = nuvio.Profile(id="p1", index=1, name="Main", locked=False, uses_primary_addons=False)
        secondary = nuvio.Profile(id="p2", index=2, name="Kids", locked=False, uses_primary_addons=True)
        grant = {"account_id": "acc1", "profile_id": "p2", "profile_index": 2}
        with (
            patch.object(addon_order.nuvio, "profiles", AsyncMock(return_value=[primary, secondary])),
            patch("app.services.nuvio_user_auth.linked_profile", return_value=secondary),
        ):
            effective, inherits = await addon_order.nuvio_effective_profile("tok", grant)
        self.assertEqual(effective.index, 1)
        self.assertTrue(inherits)


class TmdbCreditsFixTests(unittest.IsolatedAsyncioTestCase):
    async def test_transient_error_returns_degraded_false(self):
        meta = {"app_extras": {"cast": [{"name": "Yuki Kaji"}]}}
        with (
            patch.object(tmdb_credits, "has_credentials", return_value=True),
            patch.object(tmdb_credits, "tmdb_ref", return_value="tv:1429"),
            patch.object(tmdb_credits, "_cached", return_value=None),
            patch.object(tmdb_credits, "_fetch", AsyncMock(side_effect=RuntimeError("503"))),
        ):
            ok = await add_person_ids(meta, "7442", False, 1.0)
        self.assertFalse(ok)


class RowRefreshFixTests(unittest.TestCase):
    def setUp(self):
        self.client = mongomock.MongoClient()
        self.col = self.client["anisync"]["recommendations_cache"]

    def tearDown(self):
        self.client.close()

    def test_request_row_refresh_handles_null_manual_refresh_at(self):
        self.col.insert_one({"uid": "u1", "manual_refresh_at": None})
        with (
            patch.object(rec_cache, "recommendations_cache_collection", self.col),
            patch.object(rec_cache, "trigger_recommendation_update_background") as trig,
        ):
            status, secs = rec_cache.request_row_refresh({"uid": "u1", "enable_recommendations": True})
        self.assertEqual((status, secs), ("started", 0))
        trig.assert_called_once_with("u1", force=True)

    def test_request_row_refresh_handles_concurrent_doc_without_manual_refresh_at(self):
        fake_col = MagicMock()
        fake_col.update_one.return_value.matched_count = 0
        fake_col.find_one.return_value = {"uid": "u1"}
        with (
            patch.object(rec_cache, "recommendations_cache_collection", fake_col),
            patch.object(rec_cache, "trigger_recommendation_update_background") as trig,
        ):
            status, secs = rec_cache.request_row_refresh({"uid": "u1", "enable_recommendations": True})
        self.assertEqual((status, secs), ("started", 0))
        trig.assert_called_once_with("u1", force=True)

    def test_is_fresh_false_when_rotate_pending(self):
        doc = {
            "schema_version": rec_cache.CACHE_SCHEMA_VERSION,
            "settings_signature": "sig",
            "last_updated": datetime.now(UTC) - timedelta(minutes=5),
            "rotate_pending": True,
        }
        self.assertFalse(rec_cache.is_fresh(doc, signature="sig"))


class PlaybackHistoryFixTests(unittest.TestCase):
    def test_malformed_nuvio_season_episode_not_treated_as_whole_show(self):
        watched = [
            {"content_id": "tt0877057", "content_type": "series", "season": "1", "episode": "2", "title": "Death Note"},
            {"content_id": "tt0877057", "content_type": "series", "season": -1, "episode": -1, "title": "Death Note"},
            {"content_id": "tt0877057", "content_type": "series", "season": None, "episode": None, "title": "Death Note"},
        ]
        captured = []
        with patch.object(playback_history, "anime_rows", side_effect=lambda rows: (captured.extend(rows), {})[1]):
            playback_history.nuvio_rows(watched, [])
        self.assertEqual([r["whole_show"] for r in captured], [False, False, True])


if __name__ == "__main__":
    unittest.main()
