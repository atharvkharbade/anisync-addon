import tests  # noqa: F401  isort: skip

import unittest
from unittest.mock import AsyncMock, patch

from app.api import nuvio, stremio
from app.services import addon_order

KITSU_META = {"name": "meta", "types": ["series", "anime"], "idPrefixes": ["tt", "kitsu:"]}


def addon(name, mine=False, resources=(), manifest_id=None, types=("movie",), prefixes=None):
    manifest = {"id": manifest_id or name, "name": name, "resources": list(resources), "types": list(types)}
    if prefixes:
        manifest["idPrefixes"] = prefixes
    return {"transportUrl": name, "manifest": manifest, "mine": mine}


def is_mine(entry):
    return entry.get("mine", False)


CINEMETA = addon("cinemeta", resources=["meta"], manifest_id="com.linvo.cinemeta", types=("movie", "series"), prefixes=["tt"])
T_STREAMS = addon("t-streams", resources=["stream", KITSU_META])
SUBS = addon("subs", resources=["subtitles"])
ANISYNC = addon("anisync", mine=True)


class TakeoverTests(unittest.TestCase):
    def test_takes_our_shows(self):
        rules = addon_order.meta_rules
        self.assertTrue(addon_order.takes_our_shows(rules(T_STREAMS["manifest"])))
        self.assertFalse(addon_order.takes_our_shows(rules(CINEMETA["manifest"])))
        self.assertFalse(addon_order.takes_our_shows(rules(SUBS["manifest"])))
        # No id prefixes: the app asks it for every id.
        self.assertTrue(addon_order.takes_our_shows(rules({"resources": ["meta"], "types": ["series"]})))
        # Right prefix, wrong types.
        self.assertFalse(addon_order.takes_our_shows(rules({"resources": ["meta"], "types": ["channel"], "idPrefixes": ["kitsu:"]})))

    def test_meta_rules_keep_only_the_meta_resource(self):
        self.assertEqual(addon_order.meta_rules(T_STREAMS["manifest"]), [{"types": ["series", "anime"], "idPrefixes": ["tt", "kitsu:"]}])
        self.assertEqual(addon_order.meta_rules(SUBS["manifest"]), [])
        self.assertEqual(addon_order.meta_rules(None), [])


class StremioOrderTests(unittest.TestCase):
    def test_install_goes_above_the_first_takeover_or_last(self):
        self.assertEqual(addon_order.stremio_install_index([CINEMETA, SUBS, T_STREAMS]), 2)
        self.assertEqual(addon_order.stremio_install_index([CINEMETA, SUBS]), 2)
        self.assertEqual(addon_order.stremio_install_index([]), 0)

    def test_move_goes_just_above_the_first_takeover(self):
        other = addon("other", resources=[{"name": "meta", "types": ["anime"], "idPrefixes": ["mal:"]}])
        result = addon_order.stremio_reordered([CINEMETA, SUBS, T_STREAMS, other, ANISYNC], is_mine)
        self.assertEqual([entry["transportUrl"] for entry in result], ["cinemeta", "subs", "anisync", "t-streams", "other"])

    def test_move_is_none_when_nothing_above_takes_over(self):
        self.assertIsNone(addon_order.stremio_reordered([CINEMETA, ANISYNC, T_STREAMS], is_mine))
        self.assertIsNone(addon_order.stremio_reordered([CINEMETA, SUBS, ANISYNC], is_mine))
        self.assertIsNone(addon_order.stremio_reordered([CINEMETA, T_STREAMS], is_mine))

    def test_entries_carry_names_and_meta_rules(self):
        entries = addon_order.stremio_entries([T_STREAMS, ANISYNC], is_mine)
        self.assertEqual(entries[0], {"name": "t-streams", "mine": False, "meta": [{"types": ["series", "anime"], "idPrefixes": ["tt", "kitsu:"]}]})
        self.assertTrue(entries[1]["mine"])


class StremioMoveTests(unittest.IsolatedAsyncioTestCase):
    async def test_move_requires_permission_and_an_unchanged_collection(self):
        self.assertEqual(await addon_order.stremio_move({"can_manage_addons": False}, is_mine), "no_permission")
        addons = [CINEMETA, T_STREAMS, ANISYNC]
        grant = {"can_manage_addons": True, "auth_key": "k"}
        with patch.object(addon_order.stremio, "addon_collection_get", AsyncMock(return_value=(addons, 1))), \
                patch.object(addon_order.stremio, "addon_collection_set", AsyncMock()) as setter:
            self.assertEqual(await addon_order.stremio_move(grant, is_mine), "moved")
        self.assertEqual([entry["transportUrl"] for entry in setter.await_args.args[1]], ["cinemeta", "anisync", "t-streams"])
        with patch.object(addon_order.stremio, "addon_collection_get", AsyncMock(return_value=([ANISYNC, T_STREAMS], 1))):
            self.assertEqual(await addon_order.stremio_move(grant, is_mine), "already_fine")
        changed = AsyncMock(side_effect=[(addons, 1), (addons, 2)])
        with patch.object(addon_order.stremio, "addon_collection_get", changed), \
                patch.object(addon_order.stremio, "addon_collection_set", AsyncMock()) as setter:
            with self.assertRaises(Exception):
                await addon_order.stremio_move(grant, is_mine)
        setter.assert_not_awaited()


class NuvioOrderTests(unittest.IsolatedAsyncioTestCase):
    rows = [
        {"id": "a", "url": "catalog", "sort_order": 0},
        {"id": "b", "url": "t-streams", "sort_order": 1},
        {"id": "c", "url": "u-streams", "sort_order": 2},
        {"id": "d", "url": "anisync", "sort_order": 3},
    ]
    mine = staticmethod(lambda row: row["url"] == "anisync")

    def test_new_orders_put_anisync_just_above_the_named_row(self):
        self.assertEqual(addon_order.nuvio_new_orders(self.rows, self.mine, "t-streams"), {"d": 1, "b": 2, "c": 3})

    def test_new_orders_refuse_a_row_that_is_not_above_anisync(self):
        self.assertIsNone(addon_order.nuvio_new_orders(self.rows, self.mine, "missing"))
        below = [{**self.rows[3], "sort_order": 0}, *[{**row, "sort_order": row["sort_order"] + 1} for row in self.rows[:3]]]
        self.assertIsNone(addon_order.nuvio_new_orders(below, self.mine, "t-streams"))

    def test_entries_send_urls_only_for_other_addons(self):
        entries = addon_order.nuvio_entries(self.rows[2:], self.mine)
        self.assertEqual(entries, [{"url": "u-streams"}, {"mine": True}])

    async def test_room_at_top_uses_a_free_slot_or_shifts_the_list(self):
        with patch.object(addon_order.nuvio, "set_addon_order", AsyncMock()) as setter:
            self.assertEqual(await addon_order.nuvio_make_room_at_top("t", [{"id": "x", "sort_order": 3}]), 2)
            setter.assert_not_awaited()
            self.assertEqual(await addon_order.nuvio_make_room_at_top("t", self.rows[:2]), 0)
        # Shifted from the bottom up, so two rows never share an order mid-way.
        self.assertEqual([call.args[1:] for call in setter.await_args_list], [("b", 2), ("a", 1)])

    async def test_install_position_matches_stremio(self):
        rows = [{"id": "a", "url": "cat", "sort_order": 0}, {"id": "b", "url": "aio", "sort_order": 1},
                {"id": "c", "url": "subs", "sort_order": 5}]
        with patch.object(addon_order.nuvio, "set_addon_order", AsyncMock()) as setter:
            # No addon takes over: last, nothing moves.
            self.assertEqual(await addon_order.nuvio_install_position("t", rows, last=True), 6)
            # A free slot just above the target is used as is.
            self.assertEqual(await addon_order.nuvio_install_position("t", rows, above_url="subs"), 4)
            setter.assert_not_awaited()
            # No free slot: the target and everything below shift down, bottom first.
            self.assertEqual(await addon_order.nuvio_install_position("t", rows, above_url="aio"), 1)
            self.assertEqual([call.args[1:] for call in setter.await_args_list], [("c", 6), ("b", 2)])

    async def test_install_position_falls_back_to_the_top(self):
        rows = [{"id": "a", "url": "aio", "sort_order": 3}, {"id": "b", "url": "subs", "sort_order": 4}]
        with patch.object(addon_order.nuvio, "set_addon_order", AsyncMock()):
            # The browser couldn't tell, the row is gone, or the target is already first.
            self.assertEqual(await addon_order.nuvio_install_position("t", rows), 2)
            self.assertEqual(await addon_order.nuvio_install_position("t", rows, above_url="gone"), 2)
            self.assertEqual(await addon_order.nuvio_install_position("t", rows, above_url="aio"), 2)
            # "above" wins over "last" if both were sent.
            self.assertEqual(await addon_order.nuvio_install_position("t", rows, above_url="subs", last=True), 4)

    async def test_move_reports_each_outcome(self):
        owns = lambda url, _user: url == "anisync"  # noqa: E731
        with patch.object(addon_order, "nuvio_rows", AsyncMock(return_value=self.rows)), \
                patch.object(addon_order, "owns_manifest_url", side_effect=owns), \
                patch.object(addon_order.nuvio, "set_addon_order", AsyncMock()) as setter:
            self.assertEqual(await addon_order.nuvio_move("t", {}, {}, "t-streams"), "moved")
            self.assertEqual(await addon_order.nuvio_move("t", {}, {}, "gone"), "changed")
        self.assertEqual(setter.await_count, 3)
        with patch.object(addon_order, "nuvio_rows", AsyncMock(return_value=self.rows[:3])), \
                patch.object(addon_order, "owns_manifest_url", side_effect=owns):
            self.assertEqual(await addon_order.nuvio_move("t", {}, {}, "t-streams"), "not_installed")


class TestAddonOrderEdgeCases(unittest.IsolatedAsyncioTestCase):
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
