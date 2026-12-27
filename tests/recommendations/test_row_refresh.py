import tests  # noqa: F401  isort: skip

import unittest
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import mongomock

from app.routes.ui import config_form
from app.services.recommendations import cache
from app.services.recommendations import cache as rec_cache
from app.services.recommendations.slots import SLOT_IDS, choose_slot_map
from tests.support.config_page import isolated_configure_save

NOW = datetime(2026, 12, 14, 12, tzinfo=UTC)
THEME = "anisync_theme_1"


def row(anime_id, assigned_at=None):
    return {
        "seed_anilist_id": str(anime_id), "title": f"Series {anime_id}", "franchise": anime_id, "verb": "loved",
        "items": [{"id": f"anilist:{anime_id + 10}"}],
        **({"assigned_at": assigned_at} if assigned_at else {}),
    }


class RotationRequestTests(unittest.TestCase):
    def test_daily_rotation_uses_rebuild_time_even_if_slot_assigned_later(self):
        slot = SLOT_IDS[0]
        user = {"rec_item_slots": 1}
        previous = row(1, NOW + timedelta(minutes=5))
        doc = {"last_updated": NOW.replace(tzinfo=None), "rotation_signature": "same",
               "slot_map": {slot: previous}, "slot_candidates": [row(2)]}
        for age in (timedelta(hours=1), timedelta(hours=20), timedelta(hours=24, microseconds=-1)):
            self.assertFalse(cache.rotation_due(doc, "same", NOW + age))
        due = NOW + timedelta(hours=24)
        self.assertTrue(cache.rotation_due(doc, "same", due))
        self.assertEqual(choose_slot_map(user, doc, due)[slot], previous)
        doc["rotate_requested_at"] = due
        self.assertEqual(choose_slot_map(user, doc, due)[slot]["seed_anilist_id"], "2")
        self.assertTrue(cache.rotation_due(doc, "new", NOW))
        self.assertTrue(cache.rotation_due({**doc, "rotate_pending": True}, "same", NOW))

    def test_degraded_or_display_rebuild_does_not_reset_24h_rotation_clock(self):
        doc = {
            "last_rotated_at": NOW.replace(tzinfo=None),
            "last_updated": (NOW + timedelta(hours=23)).replace(tzinfo=None),
            "rotation_signature": "same",
        }
        self.assertFalse(cache.rotation_due(doc, "same", NOW + timedelta(hours=23, minutes=59)))
        self.assertTrue(cache.rotation_due(doc, "same", NOW + timedelta(hours=24)))

    def test_rows_assigned_before_a_request_are_due_and_later_ones_are_kept(self):
        slot = SLOT_IDS[0]
        cache_doc = {"slot_map": {slot: row(1, NOW - timedelta(hours=2))}, "slot_candidates": [row(2)]}
        user = {"rec_item_slots": 1}
        self.assertEqual(choose_slot_map(user, cache_doc, NOW)[slot]["seed_anilist_id"], "1")
        requested = {**cache_doc, "rotate_requested_at": NOW - timedelta(minutes=1)}
        rotated = choose_slot_map(user, requested, NOW)[slot]
        self.assertEqual((rotated["seed_anilist_id"], rotated["assigned_at"]), ("2", NOW))
        # Once rotated, the same request leaves the new row alone.
        again = {**requested, "slot_map": {slot: rotated}}
        self.assertEqual(choose_slot_map(user, again, NOW + timedelta(minutes=5))[slot]["seed_anilist_id"], "2")

    def test_a_request_never_rotates_while_history_is_incomplete(self):
        slot = SLOT_IDS[0]
        cache_doc = {
            "slot_map": {slot: row(1, NOW - timedelta(hours=2))}, "slot_candidates": [row(2)],
            "rotate_requested_at": NOW, "history_complete": False,
        }
        self.assertEqual(choose_slot_map({"rec_item_slots": 1}, cache_doc, NOW)[slot]["seed_anilist_id"], "1")

    def test_rotation_signature_ignores_display_settings(self):
        with patch.object(cache, "source_links", return_value={}):
            base = cache.rotation_signature({"uid": "u", "hide_nsfw": True, "title_language": "romaji"})
            self.assertEqual(base, cache.rotation_signature({"uid": "u", "hide_nsfw": True, "title_language": "english"}))
            self.assertNotEqual(base, cache.rotation_signature({"uid": "u", "hide_nsfw": False}))
            self.assertNotEqual(base, cache.rotation_signature({"uid": "u", "hide_nsfw": True, "excluded_genres": ["Drama"]}))


class ThemeRotationTests(unittest.IsolatedAsyncioTestCase):
    async def rows(self, previous, fill, *, rotate):
        from app.services.recommendations.pipeline import theme_rows
        from tests.recommendations.test_theme_rows import NO_WATCHED, prepared

        user = {"uid": "u", "enable_recommendations": True, "rec_theme_rows": 1, "catalogs": [THEME]}
        with (
            patch.object(theme_rows, "_fill_theme", side_effect=fill),
            patch.object(theme_rows, "request_theme_design"),
        ):
            return await theme_rows.refresh_theme_rows(user, previous, {}, NO_WATCHED, prepared(), [], rotate=rotate)

    async def test_rotate_gives_a_pinned_theme_row_a_new_theme(self):
        from tests.recommendations.test_theme_rows import item, pin

        async def fill(row, *_):
            return [item(index) for index in range(1, 9)]

        previous = {THEME: pin(item(50))}
        kept = await self.rows(previous, fill, rotate=False)
        self.assertEqual((kept[THEME]["genre"], kept[THEME]["tag"]), ("Fantasy", "Magic"))
        rotated = await self.rows(previous, fill, rotate=True)
        self.assertNotEqual((rotated[THEME]["genre"], rotated[THEME]["tag"]), ("Fantasy", "Magic"))
        self.assertEqual(len(rotated[THEME]["items"]), 8)

    async def test_rotate_keeps_the_old_theme_when_no_new_one_fills(self):
        from tests.recommendations.test_theme_rows import item, pin

        async def fill(row, *_):
            # Only the current theme still has enough titles.
            return [item(index) for index in range(1, 9)] if (row["genre"], row["tag"]) == ("Fantasy", "Magic") else []

        rotated = await self.rows({THEME: pin(item(50))}, fill, rotate=True)
        self.assertEqual((rotated[THEME]["genre"], rotated[THEME]["tag"]), ("Fantasy", "Magic"))
        self.assertEqual(len(rotated[THEME]["items"]), 8)


class RowRefreshTests(unittest.TestCase):
    def setUp(self):
        self.collection = mongomock.MongoClient().db.recommendations_cache
        patcher = patch.object(cache, "recommendations_cache_collection", self.collection)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.user = {"uid": "u1", "enable_recommendations": True}

    def test_refresh_flags_the_rows_and_rebuilds_then_cools_down(self):
        self.collection.insert_one({"uid": "u1"})
        with patch.object(cache, "trigger_recommendation_update_background") as rebuild:
            self.assertEqual(cache.request_row_refresh(self.user, NOW), ("started", 0))
            self.assertEqual(cache.request_row_refresh(self.user, NOW + timedelta(minutes=2)), ("cooldown", 180))
            self.assertEqual(cache.request_row_refresh(self.user, NOW + timedelta(minutes=5))[0], "started")
        self.assertEqual(rebuild.call_count, 2)
        rebuild.assert_called_with("u1", force=True)
        self.assertTrue(self.collection.find_one({"uid": "u1"})["rotate_pending"])

    def test_refresh_without_rows_yet_just_rebuilds(self):
        with patch.object(cache, "trigger_recommendation_update_background") as rebuild:
            self.assertEqual(cache.request_row_refresh(self.user, NOW), ("started", 0))
        rebuild.assert_called_once()

    def test_refresh_needs_recommendations_on(self):
        with patch.object(cache, "trigger_recommendation_update_background") as rebuild:
            self.assertEqual(cache.request_row_refresh({"uid": "u1"}, NOW), ("off", 0))
            self.assertEqual(cache.request_row_refresh({**self.user, "is_guest": True}, NOW), ("off", 0))
        rebuild.assert_not_called()


class SaveRebuildTests(unittest.IsolatedAsyncioTestCase):
    def user(self, **fields):
        return {
            "uid": "fixture-user", "_id": "db-id", "manifest_token": "fixture-token", "allow_legacy_uid": False,
            "enable_recommendations": True, "rec_theme_rows": 1, "catalogs": ["anisync_rec"],
            "catalogs_order": ["anisync_rec"], **fields,
        }

    async def save(self, user, form):
        with (
            isolated_configure_save(user),
            patch.object(config_form, "account_lock", side_effect=lambda _: nullcontext()),
            patch.object(config_form, "prune_theme_map"),
            patch("app.services.recommendations.cache.source_links", return_value={}),
            patch("app.services.recommendations.trigger_recommendation_update_background") as rebuild,
        ):
            await config_form.handle_configure_form(user, form)
        return rebuild

    async def test_save_without_recommendation_changes_does_not_rebuild(self):
        rebuild = await self.save(self.user(), {"enable_recommendations": "true", "rec_theme_rows": "1"})
        rebuild.assert_not_called()

    async def test_save_with_a_recommendation_change_rebuilds(self):
        rebuild = await self.save(self.user(), {"enable_recommendations": "true", "rec_theme_rows": "1",
                                                "recommendations_filter_watched": "false"})
        rebuild.assert_called_once_with("fixture-user", force=True)

    async def test_turning_recommendations_on_rebuilds(self):
        rebuild = await self.save(self.user(enable_recommendations=False),
                                  {"enable_recommendations": "true", "rec_theme_rows": "1"})
        rebuild.assert_called_once_with("fixture-user", force=True)


class TestRowRefreshEdgeCases(unittest.TestCase):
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
