import tests  # noqa: F401  isort: skip

import datetime
import unittest
import urllib.parse
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import mongomock
from jinja2 import Environment, FileSystemLoader
from quart import Quart

from app.routes.meta.stremio import map_kitsu_to_stremio
from app.services import show_page_catalogs as spc
from app.services import tmdb_credits, watched_push
from app.services.recommendations import history
from app.services.watched_titles import PushResult


class TestShowPageWarmAndTimeouts(unittest.IsolatedAsyncioTestCase):
    def test_wait_timeout_raises_for_person_and_studio_only(self):
        self.assertEqual(spc._wait_timeout("anisync_person"), 5.0)
        self.assertEqual(spc._wait_timeout("anisync_studio"), 5.0)
        self.assertEqual(spc._wait_timeout("anisync_genre"), 2.8)
        self.assertEqual(spc._wait_timeout("anisync_similar"), 2.8)
        with patch.object(spc, "_REQUEST_WAIT_SECONDS", 0.05):
            self.assertEqual(spc._wait_timeout("anisync_studio"), 0.05)

    async def test_warm_genre_catalogs_skips_fresh_and_stops_on_quota(self):
        client = mongomock.MongoClient()
        db = client["anisync_test"]
        now = spc._now_naive_utc()
        col = db.get_collection(spc._CACHE_COLLECTION)
        col.insert_one({"key": "genre:Action", "items": [{"id": 1}], "expires_at": now + datetime.timedelta(hours=20)})
        col.insert_one({"key": "genre:Comedy", "items": [{"id": 2}], "expires_at": now + datetime.timedelta(minutes=30)})

        fetched = []

        async def fake_fetch(genre: str):
            fetched.append(genre)
            if genre == "Drama":
                return [], True, False
            return [{"id": 10, "type": "ANIME", "isAdult": False}], False, False

        with (
            patch("app.services.db.db", db),
            patch("app.services.db.write_leases.db", db),
            patch.object(spc, "_fetch_genre_raw", side_effect=fake_fetch),
        ):
            warmed = await spc.warm_genre_catalogs_once(pause=0)

        self.assertEqual(warmed, 2)  # Adventure + Comedy; stopped at Drama
        self.assertEqual(fetched, ["Adventure", "Comedy", "Drama"])
        self.assertIsNotNone(col.find_one({"key": "genre:Adventure"}))
        self.assertEqual(col.find_one({"key": "genre:Comedy"})["items"], [{"id": 10, "type": "ANIME", "isAdult": False}])


class TestShowPageColonFreeLinks(unittest.IsolatedAsyncioTestCase):
    def test_map_kitsu_to_stremio_emits_dash_links(self):
        kitsu = {"data": {"id": "42", "type": "anime", "attributes": {"canonicalTitle": "Bebop", "subtype": "tv", "episodeCount": 1}}}
        details = {
            "genres": ["Action"],
            "studios": [{"id": 14, "name": "Sunrise"}],
            "staff": [{"id": 501, "name": "Watanabe", "role": "Director"}],
            "characters": [{"character": "Spike", "va_id": "al:201", "va_name": "Yamadera", "va_image": None}],
        }
        mal_cast = [{"character": "Spike", "va_id": "mal:11", "va_name": "Mal VA", "va_image": None}]
        transport = "https://anime.test/tok/manifest.json"
        enc = urllib.parse.quote(transport, safe="")

        m_al = map_kitsu_to_stremio(kitsu, "kitsu:42", show_details=details, cast_source="anilist", show_page_links=True, transport_url=transport)
        urls = {(item["category"], item["name"]): item["url"] for item in m_al["links"]}
        self.assertEqual(urls[("Studios", "Sunrise")], f"stremio:///discover/{enc}/anime/anisync_studio?genre=al-14")
        self.assertEqual(urls[("Directors", "Watanabe")], f"stremio:///discover/{enc}/anime/anisync_person?genre=al-501")
        self.assertEqual(urls[("Cast", "Yamadera")], f"stremio:///discover/{enc}/anime/anisync_person?genre=al-201")

        m_mal = map_kitsu_to_stremio(kitsu, "kitsu:42", show_details=details, cast_source="mal", cast_items=mal_cast, show_page_links=True, transport_url=transport)
        mal_urls = {(item["category"], item["name"]): item["url"] for item in m_mal["links"]}
        self.assertEqual(mal_urls[("Cast", "Mal VA")], f"stremio:///discover/{enc}/anime/anisync_person?genre=mal-11")

    def test_manifest_person_and_studio_declare_genre_slot(self):
        from app.routes.manifest.catalogs import SHOW_PAGE_CATALOGS, filter_user_catalogs

        for source in (SHOW_PAGE_CATALOGS, filter_user_catalogs({"uid": "u1", "enable_catalogs": False})):
            by_id = {c["id"]: c for c in source if c["id"] in ("anisync_genre", "anisync_studio", "anisync_person")}
            self.assertEqual(set(by_id), {"anisync_genre", "anisync_studio", "anisync_person"})
            for cid in ("anisync_studio", "anisync_person"):
                cat = by_id[cid]
                self.assertEqual(cat["extra"], [{"name": "genre", "isRequired": True}, {"name": "skip"}])
                self.assertEqual(cat["extraSupported"], ["genre", "skip"])
                self.assertEqual(cat["extraRequired"], ["genre"])
                self.assertNotIn("options", cat["extra"][0])

    async def test_handler_accepts_colon_and_dash_and_shares_cache_key(self):
        app = Quart(__name__)
        sample = [{"id": 99, "type": "ANIME", "isAdult": False}]
        studio_calls = []
        al_person_calls = []
        mal_person_calls = []
        cache_store = {}

        async def fake_studio(sid):
            studio_calls.append(sid)
            return sample, False, False

        async def fake_al_person(pid):
            al_person_calls.append(pid)
            return sample, False, False

        async def fake_mal_person(pid):
            mal_person_calls.append(pid)
            return sample, False, False

        with (
            patch.object(spc, "_read_raw_cache", side_effect=lambda k: cache_store.get(k)),
            patch.object(spc, "_write_raw_cache", side_effect=lambda k, v: cache_store.__setitem__(k, v)),
            patch.object(spc, "_fetch_studio_raw", side_effect=fake_studio),
            patch.object(spc, "_fetch_anilist_person_raw", side_effect=fake_al_person),
            patch.object(spc, "_fetch_mal_person_raw", side_effect=fake_mal_person),
            patch.object(spc, "_anilist_media_to_metas", AsyncMock(return_value=[{"id": "kitsu:1", "kitsu_id": "1", "name": "Test"}])),
            patch.object(spc, "apply_catalog_dub_filter", AsyncMock(side_effect=lambda m, *_: m)),
            patch.object(spc, "apply_content_filters", AsyncMock(side_effect=lambda m, *_, **__: m)),
            patch.object(spc, "format_catalog_metas_async", AsyncMock(side_effect=lambda m, *_: m)),
        ):
            async with app.test_request_context("/u1/catalog/anime/anisync_studio.json"):
                r0 = await spc.handle_show_page_catalog({"uid": "u1"}, "u1", "anime", "anisync_studio", {"genre": "al-14"})
                r1 = await spc.handle_show_page_catalog({"uid": "u1"}, "u1", "anime", "anisync_studio", {"studio": "al-14"})
                r2 = await spc.handle_show_page_catalog({"uid": "u1"}, "u1", "anime", "anisync_studio", {"studio": "al:14"})
                self.assertEqual(len((await r0.get_json())["metas"]), 1)
                self.assertEqual(len((await r1.get_json())["metas"]), 1)
                self.assertEqual(len((await r2.get_json())["metas"]), 1)
                self.assertEqual(studio_calls, [14])
                self.assertIn("studio:al:14", cache_store)

                r3g = await spc.handle_show_page_catalog({"uid": "u1"}, "u1", "anime", "anisync_person", {"genre": "al-501"})
                r3 = await spc.handle_show_page_catalog({"uid": "u1"}, "u1", "anime", "anisync_person", {"person": "al-501"})
                r4 = await spc.handle_show_page_catalog({"uid": "u1"}, "u1", "anime", "anisync_person", {"person": "al:501"})
                self.assertEqual(len((await r3g.get_json())["metas"]), 1)
                self.assertEqual(len((await r3.get_json())["metas"]), 1)
                self.assertEqual(len((await r4.get_json())["metas"]), 1)
                self.assertEqual(al_person_calls, [501])
                self.assertIn("person:al:501", cache_store)

                r5g = await spc.handle_show_page_catalog({"uid": "u1"}, "u1", "anime", "anisync_person", {"genre": "mal-7"})
                r5 = await spc.handle_show_page_catalog({"uid": "u1"}, "u1", "anime", "anisync_person", {"person": "mal-7"})
                r6 = await spc.handle_show_page_catalog({"uid": "u1"}, "u1", "anime", "anisync_person", {"person": "mal:7"})
                self.assertEqual(len((await r5g.get_json())["metas"]), 1)
                self.assertEqual(len((await r5.get_json())["metas"]), 1)
                self.assertEqual(len((await r6.get_json())["metas"]), 1)
                self.assertEqual(mal_person_calls, [7])
                self.assertIn("person:mal:7", cache_store)

                for bad_id, bad_filters in [
                    ("anisync_studio", {"genre": "Comedy"}),
                    ("anisync_studio", {"studio": "al_14"}),
                    ("anisync_person", {"genre": "Comedy"}),
                    ("anisync_person", {"person": "al_1"}),
                    ("anisync_person", {"person": "junk"}),
                ]:
                    bad = await spc.handle_show_page_catalog({"uid": "u1"}, "u1", "anime", bad_id, bad_filters)
                    self.assertEqual(bad.status_code, 200)
                    self.assertEqual(await bad.get_json(), {"metas": []})

            # Query-param form (?genre= and legacy ?person= / ?studio=) works identically.
            for q_path, cid in [
                ("/u1/catalog/anime/anisync_studio.json?genre=al-14", "anisync_studio"),
                ("/u1/catalog/anime/anisync_studio.json?studio=al-14", "anisync_studio"),
                ("/u1/catalog/anime/anisync_person.json?genre=al-501", "anisync_person"),
                ("/u1/catalog/anime/anisync_person.json?person=al-501", "anisync_person"),
            ]:
                async with app.test_request_context(q_path):
                    qr = await spc.handle_show_page_catalog({"uid": "u1"}, "u1", "anime", cid, {})
                    self.assertEqual(len((await qr.get_json())["metas"]), 1)

    async def test_catalog_routes_accept_genre_and_legacy_extras(self):
        from types import SimpleNamespace
        from app.factory import create_app

        db = mongomock.MongoClient()["anisync_test_routes"]
        real_app = create_app()
        access = SimpleNamespace(user={"uid": "u1", "hide_nsfw": True}, legacy=False, notice_only=False, has_notice=False)
        sample = [{"id": 99, "type": "ANIME", "isAdult": False}]
        cache_store = {}

        with (
            patch("app.services.db.db", db),
            patch("app.routes.catalog.resolve_install", return_value=access),
            patch("app.routes.catalog.is_valid_user_id", return_value=True),
            patch.object(spc, "_read_raw_cache", side_effect=lambda k: cache_store.get(k)),
            patch.object(spc, "_write_raw_cache", side_effect=lambda k, v: cache_store.__setitem__(k, v)),
            patch.object(spc, "_fetch_studio_raw", AsyncMock(return_value=(sample, False, False))),
            patch.object(spc, "_fetch_anilist_person_raw", AsyncMock(return_value=(sample, False, False))),
            patch.object(spc, "_anilist_media_to_metas", AsyncMock(return_value=[{"id": "kitsu:1", "kitsu_id": "1", "name": "Test"}])),
            patch.object(spc, "apply_catalog_dub_filter", AsyncMock(side_effect=lambda m, *_: m)),
            patch.object(spc, "apply_content_filters", AsyncMock(side_effect=lambda m, *_, **__: m)),
            patch.object(spc, "format_catalog_metas_async", AsyncMock(side_effect=lambda m, *_: m)),
        ):
            client = real_app.test_client()
            for path in (
                "/tok/catalog/anime/anisync_studio/genre=al-14.json",
                "/tok/catalog/anime/anisync_studio.json?genre=al-14",
                "/tok/catalog/anime/anisync_studio/studio=al-14.json",
                "/tok/catalog/anime/anisync_person/genre=al-501.json",
                "/tok/catalog/anime/anisync_person.json?genre=al-501",
                "/tok/catalog/anime/anisync_person/person=al-501.json",
            ):
                resp = await client.get(path)
                self.assertEqual(resp.status_code, 200, path)
                self.assertEqual(len((await resp.get_json())["metas"]), 1, path)

            empty = await client.get("/tok/catalog/anime/anisync_person/genre=Comedy.json")
            self.assertEqual(empty.status_code, 200)
            self.assertEqual(await empty.get_json(), {"metas": []})


class TestTmdbPersonSearchFallback(unittest.IsolatedAsyncioTestCase):
    def _mock_http(self, payloads: dict):
        calls = []

        async def fake_get(url, headers=None, params=None, timeout=10):
            query = (params or {}).get("query", "")
            calls.append(query)
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = {"results": payloads.get(query, [])}
            resp.raise_for_status = MagicMock()
            return resp

        client = MagicMock()
        client.get = fake_get
        return client, calls

    async def test_single_match_ambiguity_mismatch_cache_and_cap(self):
        client_db = mongomock.MongoClient()
        db = client_db["anisync_test"]
        tmdb_credits._search_inflight.clear()

        payloads = {
            "Hiroki Yasumoto": [{"id": 124653, "name": "Hiroki Yasumoto", "known_for_department": "Acting", "known_for": []}],
            "Same Dept": [
                {"id": 11, "name": "Same Dept", "known_for_department": "Acting", "known_for": [{"genre_ids": [18], "original_language": "en"}]},
                {"id": 12, "name": "Same Dept", "known_for_department": "Acting", "known_for": [{"genre_ids": [16], "original_language": "ja"}]},
            ],
            "True Ambiguous": [
                {"id": 21, "name": "True Ambiguous", "known_for_department": "Acting", "known_for": [{"genre_ids": [16], "original_language": "ja"}]},
                {"id": 22, "name": "True Ambiguous", "known_for_department": "Acting", "known_for": [{"genre_ids": [16], "original_language": "ja"}]},
            ],
            "Wrong Name": [{"id": 31, "name": "Someone Else", "known_for_department": "Acting", "known_for": []}],
            "Mixed Dept": [
                {"id": 41, "name": "Mixed Dept", "known_for_department": "Acting", "known_for": []},
                {"id": 42, "name": "Mixed Dept", "known_for_department": "Directing", "known_for": []},
            ],
        }
        http_client, calls = self._mock_http(payloads)

        meta = {
            "app_extras": {
                "cast": [
                    {"name": "Already Set", "tmdbId": 999},
                    {"name": "Hiroki Yasumoto"},
                    {"name": "Same Dept"},
                    {"name": "True Ambiguous"},
                    {"name": "Wrong Name"},
                ],
                "directors": [
                    {"name": "Mixed Dept"},
                ],
            }
        }

        with (
            patch.object(tmdb_credits, "db", db),
            patch.object(tmdb_credits, "has_credentials", return_value=True),
            patch.object(tmdb_credits, "get_client", return_value=http_client),
        ):
            ok = await tmdb_credits.resolve_missing_person_ids(meta, 2.0)

        self.assertTrue(ok)
        self.assertEqual(meta["app_extras"]["cast"][0]["tmdbId"], 999)
        self.assertEqual(meta["app_extras"]["cast"][1]["tmdbId"], 124653)
        self.assertEqual(meta["app_extras"]["cast"][2]["tmdbId"], 12)
        self.assertNotIn("tmdbId", meta["app_extras"]["cast"][3])
        self.assertNotIn("tmdbId", meta["app_extras"]["cast"][4])
        self.assertEqual(meta["app_extras"]["directors"][0]["tmdbId"], 42)
        self.assertEqual(len(calls), 5)

        # Second call hits cache cleanly with 0 HTTP calls
        calls.clear()
        meta2 = {"app_extras": {"cast": [{"name": "Hiroki Yasumoto"}]}}
        with (
            patch.object(tmdb_credits, "db", db),
            patch.object(tmdb_credits, "has_credentials", return_value=True),
            patch.object(tmdb_credits, "get_client", return_value=http_client),
        ):
            ok2 = await tmdb_credits.resolve_missing_person_ids(meta2, 2.0)
        self.assertTrue(ok2)
        self.assertEqual(calls, [])
        self.assertEqual(meta2["app_extras"]["cast"][0]["tmdbId"], 124653)

        # Cap at 6 uncached searches
        cap_payloads = {f"Actor {i}": [{"id": 500 + i, "name": f"Actor {i}", "known_for_department": "Acting"}] for i in range(9)}
        cap_client, cap_calls = self._mock_http(cap_payloads)
        meta_cap = {"app_extras": {"cast": [{"name": f"Actor {i}"} for i in range(9)]}}
        with (
            patch.object(tmdb_credits, "db", db),
            patch.object(tmdb_credits, "has_credentials", return_value=True),
            patch.object(tmdb_credits, "get_client", return_value=cap_client),
        ):
            await tmdb_credits.resolve_missing_person_ids(meta_cap, 2.0)
        self.assertEqual(len(cap_calls), 6)
        filled = [c for c in meta_cap["app_extras"]["cast"] if "tmdbId" in c]
        self.assertEqual(len(filled), 6)


class TestWatchedSyncIdConflicts(unittest.IsolatedAsyncioTestCase):
    def _row(self, tracker: str, title: str, progress: int, **ids):
        row = history._show(title, (), ids, "watching", 0, progress=progress, episodes=24)
        row["_tracker"] = tracker
        return row

    def test_simkl_and_kitsu_own_id_beat_mapping_table(self):
        client = mongomock.MongoClient()
        db = client["anisync_test"]
        # Mapping table says mal=10 <-> simkl=999 and mal=20 <-> kitsu=888
        db.fribb_mappings.insert_many([
            {"mal_id": 10, "anilist_id": 100, "kitsu_id": 500, "simkl_id": 999},
            {"mal_id": 20, "anilist_id": 200, "kitsu_id": 888, "simkl_id": 777},
        ])

        # Apothecary S3 case: MAL first + Simkl reporting its own simkl_id 111 + Kitsu
        rows_simkl = [
            self._row("mal", "Apothecary Diaries S3", 10, mal_id="10"),
            self._row("simkl", "Apothecary Diaries S3", 10, mal_id="10", simkl_id="111"),
            self._row("kitsu", "Apothecary Diaries S3", 10, kitsu_id="500"),
        ]
        # Irregular S3 case: MAL first + Kitsu reporting its own kitsu_id 457
        rows_kitsu = [
            self._row("mal", "Irregular S3", 13, mal_id="20"),
            self._row("kitsu", "Irregular S3", 13, mal_id="20", kitsu_id="457"),
        ]

        merged = history.HistoryShows()
        with patch.object(history, "db", db):
            history._merge_rows(rows_simkl + rows_kitsu, merged, tracker_totals=True)

        self.assertEqual(merged.conflicts, [])
        self.assertEqual(merged["10"]["simkl_id"], "111")
        self.assertEqual(merged["10"]["progress"], 10)
        self.assertEqual(merged["20"]["kitsu_id"], "457")
        self.assertEqual(merged["20"]["progress"], 13)

    def test_simkl_ids_for_another_season_do_not_block_agreeing_trackers(self):
        client = mongomock.MongoClient()
        db = client["anisync_test"]
        # Kitsu's mapping shares Simkl's one-show ID; Simkl tags that show with Season 3 Part 2's IDs.
        db.fribb_mappings.insert_one({"mal_id": 61987, "anilist_id": 195516, "kitsu_id": 50021, "simkl_id": 2909052})
        rows = [
            self._row("mal", "Apothecary Diaries S3", 11, mal_id="61987"),
            self._row("anilist", "Apothecary Diaries S3", 11, anilist_id="195516", mal_id="61987"),
            self._row("kitsu", "Apothecary Diaries S3", 11, kitsu_id="50021"),
            self._row("simkl", "Apothecary Diaries", 3, simkl_id="2909052", mal_id="62841", anilist_id="200927"),
        ]
        merged = history.HistoryShows()
        with patch.object(history, "db", db):
            history._merge_rows(rows, merged, tracker_totals=True)
        self.assertEqual(merged.conflicts, [])
        show = merged["61987"]
        self.assertEqual((show["anilist_id"], show["kitsu_id"]), ("195516", "50021"))
        self.assertEqual(show["progress"], 11)

    def test_true_tracker_conflict_is_dropped_and_recorded(self):
        client = mongomock.MongoClient()
        db = client["anisync_test"]
        # Two different entries merged: the trackers' own IDs clash on several fields at once.
        rows = [
            self._row("mal", "Beastars Final Season", 12, mal_id="10"),
            self._row("anilist", "Beastars Final Season", 5, anilist_id="100", mal_id="10"),
            self._row("simkl", "Beastars Final Season", 12, simkl_id="300", anilist_id="100", mal_id="11"),
            self._row("anilist", "Beastars Final Season", 3, anilist_id="101", mal_id="11"),
        ]
        merged = history.HistoryShows()
        with patch.object(history, "db", db):
            history._merge_rows(rows, merged, tracker_totals=True)

        self.assertEqual(dict(merged), {})
        self.assertEqual(len(merged.conflicts), 1)
        self.assertEqual(merged.conflicts[0]["title"], "Beastars Final Season")
        self.assertIn("MAL", merged.conflicts[0]["ids_text"])

    def test_tracker_own_id_beats_another_trackers_guess_when_one_field_clashes(self):
        client = mongomock.MongoClient()
        db = client["anisync_test"]
        db.fribb_mappings.insert_one({"mal_id": "20", "anilist_id": "200", "kitsu_id": 457, "simkl_id": "777"})
        # Irregular S3: Simkl lists an older Kitsu ID (45700-style), Kitsu's own entry and the mapping agree on 457.
        rows = [
            self._row("mal", "Irregular S3", 13, mal_id="20"),
            self._row("simkl", "Irregular S3", 13, mal_id="20", anilist_id="200", kitsu_id="111", simkl_id="777"),
            self._row("kitsu", "Irregular S3", 13, kitsu_id="457"),
        ]
        merged = history.HistoryShows()
        with patch.object(history, "db", db):
            history._merge_rows(rows, merged, tracker_totals=True)
        self.assertEqual(merged.conflicts, [])
        self.assertEqual(merged["20"]["kitsu_id"], "457")
        self.assertEqual(merged["20"]["progress"], 13)

    async def test_watched_push_records_conflicts_in_skipped_and_reasons(self):
        hist = history.HistoryShows()
        hist.conflicts.append({"title": "Beastars Final Season", "conflicts": {"mal_id": ["10", "99"]}, "ids_text": "MAL 10/99"})
        hist.conflicts.append({"title": "Kaguya Movie", "conflicts": {"kitsu_id": ["1", "2"]}, "ids_text": "Kitsu 1/2"})
        result = PushResult()
        grant = {"_id": "u1", "link_id": "lnk1", "watched_sync_enabled": True, "watched_consent": "wc1", "watched_request": "req1"}

        with (
            patch.object(watched_push, "exact_user", return_value={"uid": "u1", "is_guest": False}),
            patch.object(watched_push, "read_state", return_value={}),
            patch.object(watched_push, "read_completed_marked", return_value=set()),
            patch.object(watched_push, "fetch_tracker_shows", AsyncMock(return_value=hist)),
            patch.object(watched_push, "warm_metadata", AsyncMock(return_value=False)),
            patch.object(watched_push, "project_watched_titles", return_value=([], 0)),
        ):
            await watched_push._sync("stremio", grant, "full", result, lambda: None)

        self.assertTrue(result.partial)
        self.assertFalse(result.retry)
        self.assertEqual(result.skipped_conflicts, 2)
        self.assertIn("id_conflict:2", result.reasons)
        self.assertEqual(len(result.skipped_items), 2)
        self.assertIn("Trackers disagree on which show this is", result.skipped_items[0]["detail"])
        prog = watched_push._progress_doc("running", "pushing", "req1", 0, 0, result)
        self.assertEqual(prog["skipped"], 2)

        client = mongomock.MongoClient()
        grant_col = client["db"]["stremio_user_grants"]
        grant_col.insert_one({"_id": "u1", "link_id": "lnk1", "watched_sync_enabled": True, "watched_consent": "wc1", "watched_request": "req1"})
        with (
            patch.object(watched_push, "grants", return_value=grant_col),
            patch.object(watched_push, "account_lock", return_value=nullcontext()),
        ):
            watched_push._finish("stremio", grant, "full", result, "partial")

        saved_grant = grant_col.find_one({"_id": "u1"})
        status = watched_push.get_sync_status("stremio", saved_grant)
        self.assertEqual(status["last"]["counts"]["skipped_conflicts"], 2)
        self.assertEqual(len(status["last"]["items"]["skipped"]), 2)


class TestUiCopyAndConfirmMarkup(unittest.TestCase):
    def test_sync_help_line_and_no_window_confirm(self):
        root = Path(__file__).resolve().parent.parent
        env = Environment(loader=FileSystemLoader(str(root / "templates")))
        env.globals["static_asset"] = lambda p: f"/static/{p}"
        env.globals["url_for"] = lambda name, **kw: f"/{name}"
        env.globals["session"] = {}
        tmpl = env.get_template("playback_accounts.html")
        for provider, label in (("stremio", "Stremio"), ("nuvio", "Nuvio")):
            html = tmpl.module.watched_controls(provider, {"watched_sync_enabled": False, "resume_sync_enabled": False, "expired": False})
            self.assertIn(f"When you turn this on, your tracker history is marked in {label} once, then new episodes are marked as you watch them.", html)
            skipped_html = tmpl.module.watched_controls(
                provider,
                {
                    "watched_synced_at": datetime.datetime.now(datetime.UTC),
                    "watched_sync_status": "partial",
                    "watched_sync_counts": {"titles": 0, "written": 0, "skipped_foreign": 0, "skipped_conflicts": 2},
                    "watched_sync_items": {"checked": [], "updated": [], "skipped": [{"id": "c1", "title": "Beastars", "detail": "Trackers disagree"}]},
                },
            )
            self.assertIn('id="' + provider + '-stat-skipped">2<', skipped_html)

        nav_js = (root / "app" / "static" / "js" / "configure" / "nav.js").read_text(encoding="utf-8")
        playback_html = (root / "templates" / "playback_accounts.html").read_text(encoding="utf-8")
        base_html = (root / "templates" / "base.html").read_text(encoding="utf-8")
        self.assertNotIn("window.confirm(", nav_js)
        self.assertNotIn("window.confirm(", playback_html)
        self.assertIn("id=\"asConfirmModal\"", base_html)
        self.assertIn("window.asConfirm =", base_html)


if __name__ == "__main__":
    unittest.main()
