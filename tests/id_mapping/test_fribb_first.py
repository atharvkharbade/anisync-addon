"""Matches come from the local Fribb list first, gaps are filled, and a known ID is never replaced."""

import tests  # noqa: F401  isort: skip

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import httpx

from app.api.simkl import find_id_by_kitsu
from app.lib.id_resolver import answers, resolvers
from app.lib.id_resolver import fribb as fribb_module
from app.lib.id_resolver.fribb import correct_entry
from app.services import progress_sync
from app.services.db import ids as db_ids
from app.services.poster import id_resolver as poster_ids
from app.services.simkl_scrobble import sync_scrobble
from tests.id_mapping.fake_services import RIGHT, Base

LOOKUPS = (
    (resolvers.resolve, "100", ("200", "300")),
    (resolvers.resolve_mal_to_kitsu, "200", "100"),
    (resolvers.resolve_anilist_to_kitsu, "300", "100"),
)


class TestOrder(Base):
    async def test_show_in_fribb_needs_no_outside_request(self):
        self.fribb()
        for lookup, asked, expected in LOOKUPS:
            with self.subTest(lookup.__name__):
                self.db.id_cache.delete_many({})
                self.assertEqual(await lookup(asked), expected)
                self.assertEqual(self.saved(), [(100, "200", "300")])
        self.assertEqual(self.outside_requests(), 0)

    async def test_show_missing_from_fribb_is_looked_up_outside(self):
        # Also what happens on a new install, before the list has loaded.
        self.arm = RIGHT
        for lookup, asked, expected in LOOKUPS:
            with self.subTest(lookup.__name__):
                self.db.id_cache.delete_many({})
                self.assertEqual(await lookup(asked), expected)
        self.assertGreater(self.outside_requests(), 0)

    async def test_list_loading_during_the_lookup_is_used(self):
        async def load(_client):
            if not self.db.fribb_mappings.count_documents({}):
                self.fribb()

        for lookup, asked, expected in LOOKUPS:
            with (
                self.subTest(lookup.__name__),
                patch.object(resolvers, "ensure_fribb_mappings", load),
                patch("app.lib.id_resolver.remote.ensure_fribb_mappings", load),
            ):
                self.db.id_cache.delete_many({})
                self.db.fribb_mappings.delete_many({})
                self.assertEqual(await lookup(asked), expected)

    async def test_new_fribb_entry_wins_over_a_saved_no_match(self):
        db_ids.record_fallback_miss("mal_chain", "200", "No Kitsu mapping")
        db_ids.record_fallback_miss("anilist_chain", "300", "No Kitsu mapping")
        self.assertIsNone(await resolvers.resolve_mal_to_kitsu("200"))
        self.fribb()
        self.assertEqual(await resolvers.resolve_mal_to_kitsu("200"), "100")
        self.db.id_cache.delete_many({})
        self.assertEqual(await resolvers.resolve_anilist_to_kitsu("300"), "100")

    async def test_id_listed_twice_uses_the_original_entry(self):
        self.fribb(kitsu_id="150", mal_id="200", anilist_id="301")
        self.fribb(kitsu_id="100", mal_id="200", anilist_id="300")
        self.assertEqual(await resolvers.resolve_mal_to_kitsu("200"), "100")
        self.db.id_cache.delete_many({})
        self.assertEqual(resolvers.bulk_resolve_to_kitsu_local(["200"], [], [])["mal:200"], "100")


    async def test_known_wrong_entry_is_corrected_until_fribb_fixes_it(self):
        def mal_id(kitsu_id, listed):
            return correct_entry({"kitsu_id": kitsu_id, "mal_id": listed, "anilist_id": "1"})["mal_id"]

        self.assertEqual(mal_id(50104, "62312"), "65066")
        self.assertEqual(mal_id(50104, "70000"), "70000")
        self.assertEqual(mal_id(100, "62312"), "62312")

    async def test_saved_matches_that_contradict_the_list_are_forgotten(self):
        self.fribb()
        self.fribb(kitsu_id="101", mal_id="210", anilist_id=None)
        self.fribb(kitsu_id="150", mal_id="200", anilist_id="350")
        self.db.id_cache.insert_many([
            {"kitsu_id": 100, "mal_id": "200", "anilist_id": "300", "simkl_id": "400"},
            {"kitsu_id": 101, "mal_id": "210", "anilist_id": "310"},
            {"kitsu_id": 102, "mal_id": "220", "anilist_id": "320"},
            {"kitsu_id": 103, "imdb_id": "tt0000001"},
            {"kitsu_id": 100, "mal_id": "200", "anilist_id": "301"},
            {"kitsu_id": 104, "mal_id": "210", "anilist_id": None},
        ])
        with patch.object(fribb_module, "db", self.db):
            fribb_module._forget_wrong_matches(list(self.db.fribb_mappings.find()))
        self.assertEqual(
            self.saved(), [(100, "200", "300"), (101, "210", "310"), (102, "220", "320"), (103, None, None)]
        )


class TestMissingIds(Base):
    async def test_missing_id_is_filled_from_the_next_source(self):
        for fribb, arm in (
            ({"anilist_id": None}, RIGHT),
            ({"mal_id": None}, RIGHT),
            ({"anilist_id": None}, None),
        ):
            with self.subTest(fribb=fribb, arm=arm):
                self.db.id_cache.delete_many({})
                self.db.fribb_mappings.delete_many({})
                self.fribb(**fribb)
                self.arm = arm
                self.anizp = {"kitsu_id": 100, "mal_id": 200, "anilist_id": 300}
                self.assertEqual(await resolvers.resolve("100"), ("200", "300"))
                self.assertEqual(self.saved(), [(100, "200", "300")])

    async def test_contradicting_answer_is_not_used(self):
        self.fribb(anilist_id=None)
        self.arm = {"kitsu": 100, "myanimelist": 201, "anilist": 301}
        self.anizp = {"kitsu_id": 100, "mal_id": 202, "anilist_id": 302, "imdb_id": "tt0000001"}
        self.assertEqual(await resolvers.resolve("100"), ("200", None))
        self.assertEqual(self.saved(), [(100, "200", None)])
        self.assertNotIn("imdb_id", self.db.id_cache.find_one())

    async def test_show_with_one_id_is_looked_up_outside_only_once(self):
        for fribb, expected in (({"anilist_id": None}, ("200", None)), ({"mal_id": None}, (None, "300"))):
            with self.subTest(fribb=fribb):
                self.db.id_cache.delete_many({})
                self.db.fribb_mappings.delete_many({})
                self.fribb(**fribb)
                self.requests.clear()
                self.assertEqual(await resolvers.resolve("100"), expected)
                asked = self.outside_requests()
                self.assertGreater(asked, 0)
                for _ in range(3):
                    self.assertEqual(await resolvers.resolve("100"), expected)
                self.assertEqual(self.outside_requests(), asked)

    async def test_gap_is_looked_up_again_an_hour_after_a_source_failed(self):
        self.fribb(anilist_id=None)
        self.arm = {"kitsu": 999, "myanimelist": 998, "anilist": 997}
        self.assertEqual(await resolvers.resolve("100"), ("200", None))
        self.arm = RIGHT
        self.assertEqual(await resolvers.resolve("100"), ("200", None))
        until = self.db.id_cache.find_one()["ids_checked_until"]
        self.assertLess(until, datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=2))
        self.db.id_cache.update_one({}, {"$set": {"ids_checked_until": until - timedelta(hours=2)}})
        self.assertEqual(await resolvers.resolve("100"), ("200", "300"))

    async def test_source_not_knowing_a_show_is_not_a_failure(self):
        self.fribb(anilist_id=None)
        request = httpx.Request("GET", "https://example.invalid")
        error = httpx.HTTPStatusError("", request=request, response=httpx.Response(404, request=request))
        with patch.object(resolvers, "_try_anizp", AsyncMock(side_effect=error)):
            self.assertEqual(await resolvers.resolve("100"), ("200", None))
        until = self.db.id_cache.find_one()["ids_checked_until"]
        self.assertGreater(until, datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=23))

    async def test_saved_row_with_a_gap_is_filled_from_fribb(self):
        self.fribb()
        for mal_id, anilist_id in (("200", None), (None, "300"), (None, None)):
            with self.subTest(mal_id=mal_id, anilist_id=anilist_id):
                self.db.id_cache.delete_many({})
                self.db.id_cache.insert_one({"kitsu_id": 100, "mal_id": mal_id, "anilist_id": anilist_id})
                self.assertEqual(await resolvers.resolve("100"), ("200", "300"))
                self.assertEqual(self.saved(), [(100, "200", "300")])
        self.assertEqual(self.outside_requests(), 0)

    async def test_saved_ids_are_kept_when_fribb_differs(self):
        self.fribb(mal_id="201", anilist_id="301")
        for mal_id, anilist_id in (("200", "300"), ("200", None)):
            with self.subTest(anilist_id=anilist_id):
                self.db.id_cache.delete_many({})
                self.db.id_cache.insert_one({"kitsu_id": 100, "mal_id": mal_id, "anilist_id": anilist_id})
                self.assertEqual(await resolvers.resolve("100"), (mal_id, anilist_id))
                self.assertEqual(self.saved(), [(100, mal_id, anilist_id)])

    async def test_kitsu_can_fill_the_missing_id(self):
        self.fribb(anilist_id=None)
        with patch.object(resolvers, "_try_kitsu_own_mappings", AsyncMock(return_value=("200", "300", False))):
            self.assertEqual(await resolvers.resolve("100"), ("200", "300"))

    async def test_anilists_own_mal_link_can_fill_the_missing_id(self):
        by_mal = patch.object(resolvers, "fetch_anime_info_by_mal_id", AsyncMock(return_value={"anilist_id": "300"}))
        by_anilist = patch.object(
            resolvers, "fetch_anime_info_by_anilist_id", AsyncMock(return_value={"mal_id": "200"})
        )
        for missing in ("anilist_id", "mal_id"):
            for listed_elsewhere in (False, True):
                with self.subTest(missing=missing, listed_elsewhere=listed_elsewhere), by_mal, by_anilist:
                    self.db.id_cache.delete_many({})
                    self.db.fribb_mappings.delete_many({})
                    self.fribb(**{missing: None})
                    expected = ("200", "300")
                    if listed_elsewhere:
                        self.fribb(**{"kitsu_id": "500", "mal_id": "600", "anilist_id": "700",
                                      missing: "300" if missing == "anilist_id" else "200"})
                        expected = ("200", None) if missing == "anilist_id" else (None, "300")
                    self.assertEqual(await resolvers.resolve("100"), expected)

    async def test_list_loading_while_arm_answers_wins_for_the_caller_too(self):
        async def arm(_client, _kitsu_id):
            self.fribb()
            return "201", "301"

        with patch.object(resolvers, "_try_arm", arm):
            self.assertEqual(await resolvers.resolve("100"), ("200", "300"))
        self.assertEqual(self.saved(), [(100, "200", "300")])


class TestGuesses(Base):
    async def test_guess_is_kept_while_fribb_does_not_know_the_show(self):
        db_ids.cache_fallback_ids("100", "209", None)
        self.assertEqual(await resolvers.resolve("100"), ("209", None))
        self.assertEqual(await resolvers.resolve_mal_to_kitsu("209"), "100")
        self.assertTrue(self.db.id_cache.find_one()["is_fallback"])
        self.assertEqual(self.outside_requests(), 0)

    async def test_fribb_replaces_a_wrong_guess(self):
        for lookup, asked, expected in (
            (resolvers.resolve, "100", ("200", "300")),
            (resolvers.resolve_mal_to_kitsu, "209", "999"),
        ):
            with self.subTest(lookup.__name__):
                self.db.id_cache.delete_many({})
                self.db.fribb_mappings.delete_many({})
                db_ids.cache_fallback_ids("100", "209", None)
                self.fribb()
                self.fribb(kitsu_id="999", mal_id="209", anilist_id="309")
                self.assertEqual(await lookup(asked), expected)
                self.assertEqual(await resolvers.resolve("100"), ("200", "300"))
                self.assertIn((100, "200", "300"), self.saved())

    async def test_fribb_wins_over_a_guess_in_every_lookup(self):
        db_ids.cache_fallback_ids("100", "209", "309", "409")
        self.fribb(kitsu_id="999", mal_id="209", anilist_id="309", simkl_id="409")
        self.assertEqual(
            resolvers.bulk_resolve_to_kitsu_local(["209"], ["309"], ["409"]),
            {"mal:209": "999", "anilist:309": "999", "simkl:409": "999"},
        )
        self.assertEqual(await resolvers.resolve_simkl_to_kitsu("409"), "999")
        self.assertEqual(await resolvers.kitsu_id_from_kitsu_mappings("mal", "209"), "999")

    async def test_bulk_lookup_drops_a_guess_once_fribb_knows_the_show(self):
        db_ids.cache_fallback_ids("100", "209", "309", "409")
        find = resolvers.bulk_resolve_to_kitsu_local
        self.assertEqual(find(["209"], [], []).get("mal:209"), "100")
        self.fribb()
        self.assertEqual(find(["209"], ["309"], ["409"]), {})

    async def test_simkl_guess_is_dropped_once_fribb_knows_another_show(self):
        db_ids.cache_fallback_ids("100", "209", None, "409")
        self.fribb()
        with patch("app.api.simkl.get_anime", AsyncMock(return_value=None)):
            self.assertIsNone(await resolvers.resolve_simkl_to_kitsu("409"))

    async def test_one_sided_fribb_entry_replaces_a_guess(self):
        db_ids.cache_fallback_ids("100", "209", None)
        self.fribb(mal_id=None)
        self.assertIsNone(await resolvers.resolve_mal_to_kitsu("209"))
        self.assertEqual(self.saved(), [(100, None, "300")])

    async def test_nothing_of_a_guess_survives_a_real_match(self):
        db_ids.cache_fallback_ids("100", "209", "309", "409")
        db_ids.cache_ids("100", "200", None)
        row = self.db.id_cache.find_one()
        self.assertEqual(row["mal_id"], "200")
        for field in ("anilist_id", "simkl_id", "is_fallback"):
            self.assertNotIn(field, row)

    async def test_saving_artwork_does_not_confirm_a_guess(self):
        db_ids.cache_fallback_ids("100", "209", "309")
        db_ids.cache_art_ids("100", imdb_id="tt0000001", tmdb_id=None)
        row = self.db.id_cache.find_one()
        self.assertTrue(row["is_fallback"])
        self.assertEqual((row["mal_id"], row["imdb_id"]), ("209", "tt0000001"))


class TestSplitShows(Base):
    """Kitsu has one entry where a tracker has two: the parts must not take over each other's IDs."""

    async def test_second_part_finds_the_show_and_keeps_its_own_ids(self):
        self.fribb()
        self.arm = {"kitsu": 100, "myanimelist": 201, "anilist": 301}
        self.assertEqual(await resolvers.resolve_mal_to_kitsu("201"), "100")
        self.assertEqual(self.saved(), [(100, "200", "300")])
        asked = self.outside_requests()
        for video, expected in (
            ("mal:201:1", ("100", "201", "301")),
            ("anilist:301:1", ("100", "201", "301")),
            ("mal:200:1", ("100", "200", "300")),
            ("anilist:300:1", ("100", "200", "300")),
            ("kitsu:100:1", ("100", "200", "300")),
        ):
            with self.subTest(video):
                ids = await progress_sync.resolve_ids(progress_sync.parse_stremio_id(video))
                self.assertEqual((ids.kitsu_id, ids.mal_id, ids.anilist_id), expected)
        self.assertEqual(self.outside_requests(), asked)
        self.assertEqual(
            resolvers.bulk_resolve_to_kitsu_local(["200", "201"], ["301"], []),
            {"mal:200": "100", "mal:201": "100", "anilist:300": "100", "anilist:301": "100"},
        )

    async def test_simkl_entry_of_the_second_part_keeps_its_own_ids(self):
        db_ids.cache_ids("100", "200", "300")
        db_ids.cache_ids("100", "201", "301")
        show = {"ids": {"simkl": 401, "mal": "201", "anilist": "301"}}
        with patch("app.api.simkl.get_anime", AsyncMock(return_value=show)):
            ids = await progress_sync.resolve_ids(progress_sync.parse_stremio_id("simkl:401:1"))
        self.assertEqual((ids.kitsu_id, ids.mal_id, ids.anilist_id, ids.simkl_id), ("100", "201", "301", "401"))
        self.assertIsNone(self.db.id_cache.find_one().get("simkl_id"))
        self.assertEqual(resolvers.bulk_resolve_to_kitsu_local([], [], ["401"])["simkl:401"], "100")

    async def test_simkls_own_match_for_a_kitsu_only_show_is_checked(self):
        self.fribb(kitsu_id="101", mal_id="201", anilist_id="301", simkl_id="401")
        failed = RuntimeError("offline")
        for answer, expected, lookups in (
            ("400", "400", 1),
            ("401", None, 1),  # Fribb lists it under another show.
            (None, None, 1),
            (failed, None, 2),  # Asked again, as nothing was learned.
        ):
            with self.subTest(answer=answer):
                self.db.id_fallback_misses.delete_many({})
                self.db.id_cache.delete_many({})
                lookup = AsyncMock(side_effect=[answer, answer])
                with patch("app.api.simkl.find_id_by_kitsu", lookup):
                    for _ in range(1 if expected else 2):
                        ids = await progress_sync.resolve_ids(progress_sync.parse_stremio_id("kitsu:100:1"))
                        self.assertEqual((ids.kitsu_id, ids.mal_id, ids.anilist_id, ids.simkl_id), ("100", None, None, expected))
                self.assertEqual(lookup.await_count, lookups)

    async def test_simkl_match_must_be_one_number(self):
        for listed, expected in (([400], "400"), ([400, 400], "400"), ([400, 401], None), (["unknown"], None), ([], None)):
            reply = self.reply([{"ids": {"simkl": simkl_id}} for simkl_id in listed])
            with self.subTest(listed), patch("app.api.simkl._request", AsyncMock(return_value=reply)):
                self.assertEqual(await find_id_by_kitsu("100"), expected)

    async def test_simkl_is_never_updated_by_kitsu_id_alone(self):
        user = {"uid": "1", "simkl_access_token": "token", "simkl_enabled": True, "simkl_sync_progress": True}
        ids = progress_sync.ResolvedIds("100", None, None, None)
        with patch.object(progress_sync, "sync_simkl", AsyncMock()) as write:
            results = await progress_sync.sync_episode(
                user, ids, 1, content_type="series", trackers={"simkl"}, bookkeep=False,
            )
        write.assert_not_awaited()
        self.assertEqual((results["simkl"].status, results["simkl"].reason), ("skipped", "no ID mapping"))
        played = {"content_type": "series", "duration": 100, "current_time": 90, "threshold": 75, "parsed": {"episode": 1}}
        with (
            patch("app.services.db.tokens.simkl_pause_until", return_value=None),
            patch("app.api.simkl.scrobble", AsyncMock()) as write,
        ):
            result = await sync_scrobble(user, ids, played, "stop", lambda _token: None)
        write.assert_not_awaited()
        self.assertEqual((result.status, result.reason), ("skipped", "no ID mapping"))

    async def test_two_workers_saving_at_once_do_not_mix_their_answers(self):
        for first in (None, ("200", None)):
            with self.subTest(first=first):
                self.db.id_cache.delete_many({})
                if first:
                    db_ids.cache_ids("100", *first)
                merge, other_worker = db_ids._merge_answer, [("200", "300")]

                def slow_merge(*args, merge=merge, other_worker=other_worker):
                    result = merge(*args)
                    if other_worker:
                        db_ids.cache_ids("100", *other_worker.pop())
                    return result

                with patch.object(db_ids, "_merge_answer", slow_merge):
                    self.assertEqual(db_ids.cache_ids("100", "201", None), ("200", "300"))
                self.assertEqual(self.saved(), [(100, "200", "300")])

    async def test_contradicting_answer_fills_no_gap(self):
        self.fribb(anilist_id=None)
        self.assertEqual(db_ids.cache_ids("100", "201", "301", simkl_id="401", imdb_id="tt0000001"), ("200", None))
        row = self.db.id_cache.find_one()
        self.assertEqual(self.saved(), [(100, "200", None)])
        self.assertNotIn("simkl_id", row)
        self.assertNotIn("imdb_id", row)

    async def test_contradicting_answer_cannot_take_another_shows_id(self):
        self.fribb()
        self.fribb(kitsu_id="500", mal_id="600", anilist_id=None)
        db_ids.cache_ids("100", "600", "700")
        self.assertEqual(await resolvers.resolve_mal_to_kitsu("600"), "500")
        self.assertEqual(await resolvers.resolve_anilist_to_kitsu("700"), "100")

    async def test_half_answers_about_different_shows_are_not_joined(self):
        self.fribb(kitsu_id="500", mal_id="600", anilist_id="700")
        self.arm = {"kitsu": 100, "myanimelist": 200, "anilist": None}
        self.anizp = {"kitsu_id": 100, "anilist_id": 700}
        self.assertEqual(await resolvers.resolve("100"), ("200", None))

    async def test_gap_is_not_filled_with_another_shows_id(self):
        self.fribb(anilist_id=None)
        self.fribb(kitsu_id="500", mal_id="600", anilist_id="700")
        self.assertEqual(db_ids.cache_ids("100", "200", "700"), ("200", None))
        self.assertEqual(await resolvers.resolve_anilist_to_kitsu("700"), "500")

    async def test_unknown_show_does_not_get_another_shows_ids(self):
        self.fribb()
        self.arm = {"kitsu": 101, "myanimelist": 200, "anilist": 300}
        with patch.object(resolvers, "_try_kitsu_own_mappings", AsyncMock(return_value=("200", "300", False))):
            self.assertEqual(await resolvers.resolve("101"), (None, None))
        self.assertEqual(self.saved(), [])
        self.assertEqual(db_ids.cache_ids("101", "200", "300", simkl_id="400"), (None, None))
        self.assertEqual(self.saved(), [])
        db_ids.cache_fallback_ids("101", "209", None)
        db_ids.cache_ids("101", "200", "300", simkl_id="400")
        self.assertEqual(self.saved(), [(101, "209", None)])

    async def test_more_complete_answer_about_a_part_is_used(self):
        db_ids.cache_ids("100", "200", "300")
        db_ids.cache_ids("100", "201", None)
        db_ids.cache_ids("100", "201", "301")
        self.assertEqual(db_ids.get_cached_ids_by_mal("201")["anilist_id"], "301")

    async def test_entries_about_the_same_part_are_joined(self):
        db_ids.cache_ids("100", "200", "300")
        db_ids.cache_ids("100", "201", "301")
        db_ids.cache_ids("100", "202", "302")
        db_ids.cache_ids("100", "201", None, simkl_id="401")
        row = db_ids.get_cached_ids_by_simkl("401")
        self.assertEqual((row["mal_id"], row["anilist_id"], row["simkl_id"]), ("201", "301", "401"))

    async def test_saved_ids_are_never_replaced(self):
        db_ids.cache_ids("100", "200", "300", simkl_id="400")
        db_ids.cache_ids("100", "200", "300", simkl_id="401")
        db_ids.cache_ids("100", "210", "310", simkl_id="410")
        self.assertEqual(self.saved(), [(100, "200", "300")])
        self.assertEqual(self.db.id_cache.find_one()["simkl_id"], "400")

    async def test_artwork_lookup_ignores_an_answer_about_another_show(self):
        db_ids.cache_ids("100", "200", "300")
        self.anizp = {"kitsu_id": 999, "mal_id": 998, "anilist_id": 300, "imdb_id": "tt9999999"}
        await poster_ids.background_resolve_external_ids("100", "200", "300")
        self.assertEqual(self.saved(), [(100, "200", "300")])
        self.assertNotIn("imdb_id", self.db.id_cache.find_one())


class TestTitleMatch(Base):
    async def check(self, **known):
        with patch.object(resolvers, "search_kitsu_by_title", AsyncMock(return_value="100")):
            return await resolvers._verified_title_fallback(
                {"titles": ["Some Show"]}, source="mal", source_id="1", **known
            )

    async def test_fribb_confirms_or_rejects_without_outside_requests(self):
        self.fribb()
        self.assertEqual(await self.check(mal_id="200"), "100")
        self.assertIsNone(await self.check(mal_id="555"))
        self.assertEqual(self.outside_requests(), 0)

    async def test_show_saved_as_another_one_is_rejected(self):
        db_ids.cache_ids("100", "200", "300")
        with (
            patch.object(resolvers, "_try_arm", AsyncMock(return_value=(None, None))),
            patch.object(resolvers, "_try_anizp", AsyncMock(return_value=(None, None, {}))),
        ):
            self.assertIsNone(await self.check(mal_id="209"))
            self.assertEqual(self.saved(), [(100, "200", "300")])

    async def test_disagreeing_sources_are_not_joined(self):
        self.fribb(mal_id=None)
        self.arm = {"kitsu": 100, "myanimelist": 201, "anilist": 301}
        self.assertIsNone(await self.check(mal_id="201"))
        self.assertEqual(self.saved(), [])

    async def test_one_sided_fribb_entry_is_completed_before_comparing(self):
        self.fribb(anilist_id=None)
        self.arm = RIGHT
        self.assertEqual(await self.check(anilist_id="300"), "100")
        self.db.id_cache.delete_many({})
        self.assertIsNone(await self.check(mal_id="200", anilist_id="301"))


class TestBrokenSourceWarning(Base):
    async def test_many_wrong_answers_give_one_warning(self):
        def errors(count, source="ARM"):
            with self.assertLogs("anisync.idmap", "ERROR") as logs:
                answers.logger.error("start")
                for _ in range(count):
                    with self.assertRaises(answers.WrongIdError):
                        answers.check_answered_id(source, 1, 2)
            return logs.output[1:]

        with patch.object(answers.time, "monotonic", side_effect=lambda: self.now):
            self.now = 10_000
            self.assertEqual(errors(9), [])
            broken = errors(30)
            self.assertEqual(len(broken), 1)
            self.assertIn("ARM LOOKS BROKEN", broken[0])
            self.assertEqual(errors(9, "ani.zip"), [])
            self.now += 3600
            self.assertEqual(len(errors(10)), 1)

    async def test_a_few_spread_out_wrong_answers_are_not_reported(self):
        now = [10_000]
        with patch.object(answers.time, "monotonic", side_effect=lambda: now[0]):
            with self.assertNoLogs("anisync.idmap", "ERROR"):
                for _ in range(30):
                    now[0] += 120
                    with self.assertRaises(answers.WrongIdError):
                        answers.check_answered_id("ARM", 1, 2)
