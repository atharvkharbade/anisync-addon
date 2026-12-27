"""Config, language, provider, catalog, search and failure combinations."""

import tests  # noqa: F401  isort: skip

import asyncio
import copy
import datetime
import html
import json
import math
import os
import sys
import time
import unittest
import urllib.parse
from unittest.mock import AsyncMock, MagicMock, patch

from app.factory import create_app
from app.lib.languages import (
    SUPPORTED_METADATA_LANGUAGES,
    get_anizp_language_key,
    get_tvdb_language_codes,
    normalize_metadata_language,
)
from app.lib.meta_providers import (
    _normalize_provider_choice,
    get_effective_meta_providers,
    normalize_backdrop_pref,
    pick_backdrop,
)
from app.routes.catalog.formatting import format_catalog_metas
from app.routes.manifest.builder import build_user_manifest
from app.routes.meta.stremio import (
    _normalize_iso_released,
    map_kitsu_to_stremio,
    unescape_meta_text,
)
from app.services.tvdb import pick_tvdb_poster


def _make_mock_db():
    db = MagicMock()
    collections = {}

    def get_collection(name):
        if name not in collections:
            col = MagicMock()
            col.find_one.return_value = None
            cursor = MagicMock()
            cursor.__iter__.return_value = iter([])
            cursor.sort.return_value = []
            col.find.return_value = cursor
            col.update_one.return_value = MagicMock(acknowledged=True)
            col.insert_one.return_value = MagicMock(acknowledged=True)
            col.delete_one.return_value = MagicMock(acknowledged=True)
            collections[name] = col
        return collections[name]

    db.get_collection.side_effect = get_collection
    for col_name in [
        "users",
        "id_cache",
        "fribb_mappings",
        "tvdb_translation_cache",
        "tvdb_episodes_cache",
        "tvdb_meta_cache",
        "anizp_meta_cache",
        "cinemeta_meta_cache",
        "anilist_meta_cache",
        "discovery_catalogs_cache",
        "kitsu_search_cache",
    ]:
        setattr(db, col_name, get_collection(col_name))
    return db, collections


# ===========================================================================
# 1. Multi-Language & Category Matrix across all 11 Languages (55 tests)
# ===========================================================================

_LANGUAGES_11 = [
    ("eng", "Attack on Titan", "English synopsis.", "To You, in 2,000 Years"),
    ("fra", "L'Attaque des Titans", "Synopsis FR.", "À toi qui vis 2000 ans plus tard"),
    ("spa", "Ataque a los Titanes", "Sinopsis ES.", "A ti, 2,000 años en el futuro"),
    ("deu", "Attack on Titan DE", "Deutsche Zusammenfassung.", "An dich in 2000 Jahren"),
    ("ita", "L'Attacco dei Giganti", "Sinossi italiana.", "A te, fra 2000 anni"),
    ("pt", "Ataque dos Titãs BR", "Sinopse PT-BR.", "Para Você, 2000 Anos No Futuro"),
    ("por", "Ataque dos Titãs PT", "Sinopse PT-PT.", "A Ti, Daqui a 2000 Anos"),
    ("rus", "Атака титанов", "Описание на русском языке.", "К тебе, спустя 2000 лет"),
    ("kor", "진격의 거인", "한국어 줄거리입니다.", "2000년 후의 너에게"),
    ("zho", "进击的巨人", "简体中文剧情简介。", "致二千年后的你"),
    ("jpn", "進撃の巨人", "日本語のあらすじです。", "二千年後の君へ"),
]


class TestMultilangAll11Languages(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.app = create_app()

    async def _run_meta_request(
        self,
        lang: str,
        media_type: str,
        meta_id: str,
        kitsu_data: dict,
        anizp_data: dict,
        tvdb_translation: dict | None = None,
        tvdb_episodes: list | None = None,
        cinemeta_data: dict | None = None,
    ):
        db_mock, _ = _make_mock_db()
        user = {
            "uid": f"u_{lang}",
            "manifest_token": f"tok_{lang}",
            "metadata_language": lang,
            "metadata_provider": "tvdb",
            "title_language": "english",
        }
        with (
            patch("app.routes.install_access.lookup_user_key", return_value=(user, "token")),
            patch("app.routes.meta.is_valid_user_id", return_value=True),
            patch("app.services.db.db", db_mock),
            patch("app.services.db.get_user_anime_meta_status", return_value=None),
            patch("app.services.db.get_user_watch_progress", return_value=0),
            patch("app.services.db.get_cached_ids", return_value={"imdb_id": "tt2560140", "tvdb_id": "267440"}),
            patch("app.routes.meta.resolve", AsyncMock(return_value=("16498", "16498"))),
            patch("app.routes.meta.fetch_kitsu_meta", AsyncMock(return_value=kitsu_data)),
            patch("app.routes.meta.fetch_anizp_metadata", AsyncMock(return_value=anizp_data)),
            patch("app.routes.meta.fetch_cinemeta_metadata", AsyncMock(return_value=cinemeta_data or {})),
            patch("app.routes.meta.get_show_details", AsyncMock(return_value={})),
            patch("app.services.tvdb.fetch_tvdb_translation", AsyncMock(return_value=tvdb_translation or {})),
            patch("app.services.tvdb.fetch_tvdb_episodes", AsyncMock(return_value=tvdb_episodes or [])),
            patch("app.services.tvdb.fetch_tvdb_posters", AsyncMock(return_value={})),
            patch("app.services.tvdb.fetch_tvdb_artworks", AsyncMock(return_value=[])),
            patch("app.services.fanart.fetch_fanart", AsyncMock(return_value={})),
        ):
            async with self.app.test_client() as tc:
                resp = await tc.get(f"/tok_{lang}/meta/{media_type}/{meta_id}.json")
            self.assertEqual(resp.status_code, 200)
            data = json.loads(await resp.get_data(as_text=True))
            return data.get("meta", {})


def _make_tv_series_test(lang_code, expected_title, expected_overview, expected_ep1):
    async def _test(self):
        kitsu = {
            "data": {
                "id": "7442",
                "type": "anime",
                "attributes": {
                    "canonicalTitle": "Attack on Titan",
                    "subtype": "tv",
                    "episodeCount": 1,
                    "synopsis": "English Kitsu synopsis.",
                    "startDate": "2013-04-07",
                },
            }
        }
        anizp = {
            "mappings": {"thetvdb_id": 267440, "imdb_id": "tt2560140"},
            "episodes": {"1": {"seasonNumber": 1, "episodeNumber": 1, "title": {"en": "Fall of Shiganshina"}}},
        }
        trans = {"name": expected_title, "overview": expected_overview, "language": lang_code}
        eps = [{"id": 1, "seasonNumber": 1, "number": 1, "name": expected_ep1, "overview": "Ep overview"}]

        meta = await self._run_meta_request(lang_code, "series", "kitsu:7442", kitsu, anizp, trans, eps)
        if lang_code == "eng":
            self.assertEqual(meta.get("name"), "Attack on Titan")
        else:
            self.assertEqual(meta.get("name"), expected_title)
            self.assertIn(expected_overview, meta.get("description", ""))
        self.assertTrue(len(meta.get("videos", [])) >= 1)
        self.assertEqual(meta["videos"][0].get("title"), expected_ep1)

    return _test


def _make_split_cour_test(lang_code, _title, _overview, expected_ep1):
    async def _test(self):
        kitsu = {
            "data": {
                "id": "45619",
                "type": "anime",
                "attributes": {
                    "canonicalTitle": "SPY x FAMILY Part 2",
                    "subtype": "tv",
                    "episodeCount": 1,
                    "synopsis": "The second half of SPY x FAMILY.",
                    "startDate": "2022-10-01",
                },
            }
        }
        anizp = {
            "mappings": {"thetvdb_id": 395123, "imdb_id": "tt13706018"},
            "episodes": {"1": {"seasonNumber": 1, "episodeNumber": 13, "title": {"en": "Project Apple"}}},
        }
        trans = {"name": "SPY x FAMILY (Parent Show)", "overview": "Parent show overview"}
        eps = [{"id": 13, "seasonNumber": 1, "number": 13, "name": f"{expected_ep1} - Part 2", "overview": "Ov"}]

        meta = await self._run_meta_request(lang_code, "series", "kitsu:45619", kitsu, anizp, trans, eps)
        self.assertEqual(meta.get("name"), "SPY x FAMILY Part 2")
        self.assertEqual(meta.get("description"), "The second half of SPY x FAMILY.")
        self.assertTrue(len(meta.get("videos", [])) >= 1)
        self.assertEqual(meta["videos"][0].get("title"), f"{expected_ep1} - Part 2")

    return _test


def _make_movie_test(lang_code, expected_title, expected_overview, _ep1):
    async def _test(self):
        kitsu = {
            "data": {
                "id": "11614",
                "type": "anime",
                "attributes": {
                    "canonicalTitle": "Your Name.",
                    "subtype": "movie",
                    "synopsis": "Kitsu movie synopsis.",
                    "startDate": "2016-08-26",
                },
            }
        }
        anizp = {"mappings": {"thetvdb_id": 310577, "imdb_id": "tt5311514"}}
        trans = {"name": f"{expected_title} Film", "overview": expected_overview, "language": lang_code}

        meta = await self._run_meta_request(lang_code, "movie", "kitsu:11614", kitsu, anizp, trans)
        if lang_code == "eng":
            self.assertEqual(meta.get("name"), "Your Name.")
        else:
            self.assertEqual(meta.get("name"), f"{expected_title} Film")
            self.assertIn(expected_overview, meta.get("description", ""))
        self.assertTrue(len(meta.get("videos", [])) == 1)
        self.assertEqual(meta["videos"][0].get("released"), "2016-08-26T00:00:00Z")

    return _test


def _make_season0_ova_test(lang_code, expected_title, _overview, _ep1):
    async def _test(self):
        kitsu = {
            "data": {
                "id": "8674",
                "type": "anime",
                "attributes": {
                    "canonicalTitle": "Attack on Titan: No Regrets",
                    "subtype": "special",
                    "episodeCount": 1,
                    "synopsis": "Levi origin OVA.",
                    "startDate": "2014-12-09",
                },
            }
        }
        anizp = {
            "mappings": {"thetvdb_id": 267440, "imdb_id": "tt2560140"},
            "episodes": {"1": {"seasonNumber": 0, "episodeNumber": 1, "title": {"en": "No Regrets Part 1"}}},
        }
        trans = {"name": f"Parent Attack on Titan in {lang_code}", "overview": "Parent series synopsis"}

        meta = await self._run_meta_request(lang_code, "series", "kitsu:8674", kitsu, anizp, trans)
        self.assertEqual(meta.get("name"), "Attack on Titan: No Regrets")
        self.assertEqual(meta.get("description"), "Levi origin OVA.")

    return _test


def _make_reordered_season_test(lang_code, expected_title, _overview, _ep1):
    async def _test(self):
        kitsu = {
            "data": {
                "id": "11440",
                "type": "anime",
                "attributes": {
                    "canonicalTitle": "Attack on Titan Season 2",
                    "subtype": "tv",
                    "episodeCount": 1,
                    "synopsis": "Season 2 synopsis.",
                    "startDate": "2017-04-01",
                },
            }
        }
        anizp = {
            "mappings": {"thetvdb_id": 267440, "imdb_id": "tt2560140"},
            "episodes": {"1": {"seasonNumber": 2, "episodeNumber": 1, "title": {"en": "Beast Titan"}}},
        }
        trans = {"name": f"{expected_title} S1", "overview": "S1 Premise"}

        meta = await self._run_meta_request(lang_code, "series", "kitsu:11440", kitsu, anizp, trans)
        self.assertEqual(meta.get("name"), "Attack on Titan Season 2")
        self.assertEqual(meta.get("description"), "Season 2 synopsis.")

    return _test


# Dynamically register 55 tests across all 11 languages
for _code, _title, _ov, _ep in _LANGUAGES_11:
    setattr(TestMultilangAll11Languages, f"test_tv_series_{_code}", _make_tv_series_test(_code, _title, _ov, _ep))
    setattr(TestMultilangAll11Languages, f"test_split_cour_{_code}", _make_split_cour_test(_code, _title, _ov, _ep))
    setattr(TestMultilangAll11Languages, f"test_movie_{_code}", _make_movie_test(_code, _title, _ov, _ep))
    setattr(TestMultilangAll11Languages, f"test_season0_ova_{_code}", _make_season0_ova_test(_code, _title, _ov, _ep))
    setattr(TestMultilangAll11Languages, f"test_reordered_season2_{_code}", _make_reordered_season_test(_code, _title, _ov, _ep))


# ===========================================================================
# 2. Language Normalization & Mapping Matrix (37 tests)
# ===========================================================================

_LANGUAGE_NORMALIZATION_CASES = [
    # Canonical 11
    ("canonical_eng", "eng", "eng", ("eng", None), "en"),
    ("canonical_fra", "fra", "fra", ("fra", None), "fr"),
    ("canonical_spa", "spa", "spa", ("spa", None), "es"),
    ("canonical_deu", "deu", "deu", ("deu", None), "de"),
    ("canonical_ita", "ita", "ita", ("ita", None), "it"),
    ("canonical_pt", "pt", "pt", ("pt", "por"), "pt-BR"),
    ("canonical_por", "por", "por", ("por", "pt"), "pt"),
    ("canonical_rus", "rus", "rus", ("rus", None), "ru"),
    ("canonical_kor", "kor", "kor", ("kor", None), "ko"),
    ("canonical_zho", "zho", "zho", ("zho", None), "zh-Hans"),
    ("canonical_jpn", "jpn", "jpn", ("jpn", None), "ja"),
    # Aliases
    ("alias_en", "en", "eng", ("eng", None), "en"),
    ("alias_english", "english", "eng", ("eng", None), "en"),
    ("alias_fr", "fr", "fra", ("fra", None), "fr"),
    ("alias_fre", "fre", "fra", ("fra", None), "fr"),
    ("alias_francais", "français", "fra", ("fra", None), "fr"),
    ("alias_es", "es", "spa", ("spa", None), "es"),
    ("alias_espanol", "español", "spa", ("spa", None), "es"),
    ("alias_de", "de", "deu", ("deu", None), "de"),
    ("alias_deutsch", "deutsch", "deu", ("deu", None), "de"),
    ("alias_it", "it", "ita", ("ita", None), "it"),
    ("alias_italiano", "italiano", "ita", ("ita", None), "it"),
    ("alias_pt_br", "pt-br", "pt", ("pt", "por"), "pt-BR"),
    ("alias_pt_pt", "pt-pt", "por", ("por", "pt"), "pt"),
    ("alias_br", "br", "pt", ("pt", "por"), "pt-BR"),
    ("alias_ru", "ru", "rus", ("rus", None), "ru"),
    ("alias_russian", "russian", "rus", ("rus", None), "ru"),
    ("alias_russkiy", "русский", "rus", ("rus", None), "ru"),
    ("alias_ko", "ko", "kor", ("kor", None), "ko"),
    ("alias_korean", "korean", "kor", ("kor", None), "ko"),
    ("alias_hangugeo", "한국어", "kor", ("kor", None), "ko"),
    ("alias_zh", "zh", "zho", ("zho", None), "zh-Hans"),
    ("alias_zh_cn", "zh-cn", "zho", ("zho", None), "zh-Hans"),
    ("alias_zh_hans", "zh-hans", "zho", ("zho", None), "zh-Hans"),
    ("alias_zhongwen", "中文", "zho", ("zho", None), "zh-Hans"),
]


class TestLanguageNormalizationMatrix(unittest.TestCase):
    def test_all_11_canonical_languages_present(self):
        expected_keys = {"eng", "fra", "spa", "deu", "ita", "pt", "por", "rus", "kor", "zho", "jpn"}
        self.assertEqual(set(SUPPORTED_METADATA_LANGUAGES.keys()), expected_keys)

    def test_empty_string_defaults_eng(self):
        self.assertEqual(normalize_metadata_language(""), "eng")
        self.assertEqual(normalize_metadata_language("   "), "eng")

    def test_none_value_defaults_eng(self):
        self.assertEqual(normalize_metadata_language(None), "eng")

    def test_unknown_language_code_defaults_eng(self):
        self.assertEqual(normalize_metadata_language("klingon"), "eng")
        self.assertEqual(normalize_metadata_language("xyz_unknown"), "eng")

    def test_case_and_whitespace_insensitivity(self):
        self.assertEqual(normalize_metadata_language("  RUS  "), "rus")
        self.assertEqual(normalize_metadata_language("KO"), "kor")
        self.assertEqual(normalize_metadata_language("ZH-HANS"), "zho")
        self.assertEqual(normalize_metadata_language("Pt-Br"), "pt")


def _make_norm_case_test(raw_input, expected_norm, expected_tvdb, expected_anizp):
    def _test(self):
        self.assertEqual(normalize_metadata_language(raw_input), expected_norm)
        self.assertEqual(get_tvdb_language_codes(raw_input), expected_tvdb)
        self.assertEqual(get_anizp_language_key(raw_input), expected_anizp)

    return _test


for _tname, _raw, _norm, _tvdb_pair, _anizp_code in _LANGUAGE_NORMALIZATION_CASES:
    setattr(
        TestLanguageNormalizationMatrix,
        f"test_norm_{_tname}",
        _make_norm_case_test(_raw, _norm, _tvdb_pair, _anizp_code),
    )


# ===========================================================================
# 3. Catalogs, Genres, Years & Pagination Matrix (40 tests)
# ===========================================================================


class TestCatalogsGenresYearsPagination(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.app = create_app()

    async def _request_catalog(self, catalog_id: str, extra_params: str = ""):
        sample_meta = [{"id": "kitsu:7442", "name": "Attack on Titan", "type": "series", "airing_day": "Monday", "season": "SPRING"}]
        db_mock, collections = _make_mock_db()
        collections["discovery_catalogs_cache"].find_one.return_value = {
            "catalog_id": catalog_id,
            "metas": sample_meta,
            "expires_at": None,
        }
        user = {
            "uid": "u_cat",
            "manifest_token": "tok_cat",
            "metadata_language": "eng",
            "enable_discovery_catalogs": True,
            "is_guest": True,
        }
        with (
            patch("app.routes.install_access.lookup_user_key", return_value=(user, "token")),
            patch("app.services.db.db", db_mock),
            patch("app.routes.catalog.discovery.handler.db", db_mock),
        ):
            async with self.app.test_client() as tc:
                url = f"/tok_cat/catalog/anime/{catalog_id}.json?audio=all{extra_params}"
                resp = await tc.get(url)
            self.assertEqual(resp.status_code, 200)
            data = json.loads(await resp.get_data(as_text=True))
            return data.get("metas", [])


# 7 Discovery Catalogs
for _cid in [
    "anisync_trending",
    "anisync_schedule",
    "anisync_seasonal",
    "anisync_top_airing",
    "anisync_highest_rated",
    "anisync_most_popular",
    "anisync_spotlight",
]:
    def _make_cat_test(c):
        async def _test(self):
            metas = await self._request_catalog(c)
            self.assertTrue(len(metas) >= 1)
            self.assertEqual(metas[0]["id"], "kitsu:7442")
        return _test
    setattr(TestCatalogsGenresYearsPagination, f"test_catalog_{_cid}", _make_cat_test(_cid))

# 10 Genre Filters
for _g in ["Action", "Adventure", "Comedy", "Drama", "Fantasy", "Romance", "Sci-Fi", "Slice of Life", "Mystery", "Supernatural"]:
    def _make_genre_test(genre_name):
        async def _test(self):
            metas = await self._request_catalog("anisync_top_airing", f"&genre={genre_name}")
            self.assertTrue(len(metas) >= 1)
        return _test
    clean_name = _g.replace(" ", "_").replace("-", "_")
    setattr(TestCatalogsGenresYearsPagination, f"test_genre_filter_{clean_name}", _make_genre_test(_g))

# 8 Schedule & Seasonal Subfilters
for _day in ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]:
    def _make_schedule_test(d):
        async def _test(self):
            metas = await self._request_catalog("anisync_schedule", f"&genre={d.capitalize()}")
            self.assertTrue(len(metas) >= 1)
        return _test
    setattr(TestCatalogsGenresYearsPagination, f"test_schedule_day_{_day}", _make_schedule_test(_day))


async def _test_seasonal_spring(self):
    metas = await self._request_catalog("anisync_seasonal", "&genre=Spring")
    self.assertTrue(len(metas) >= 1)


setattr(TestCatalogsGenresYearsPagination, "test_seasonal_subfilter_spring", _test_seasonal_spring)

# 6 Pagination & Skip Boundaries
for _skip_val in ["0", "20", "100", "-5", "invalid_non_int", "9999999"]:
    def _make_skip_test(s):
        async def _test(self):
            metas = await self._request_catalog("anisync_trending", f"&skip={s}")
            self.assertIsInstance(metas, list)
        return _test
    clean_skip = str(_skip_val).replace("-", "neg_")
    setattr(TestCatalogsGenresYearsPagination, f"test_pagination_skip_{clean_skip}", _make_skip_test(_skip_val))

# 9 Search Queries across Unicode / Non-Latin scripts
_SEARCH_QUERIES = [
    ("english", "Attack on Titan"),
    ("romaji", "Shingeki no Kyojin"),
    ("kanji_japanese", "進撃の巨人"),
    ("katakana", "エヴァンゲリオン"),
    ("hangul_korean", "나 혼자만 레벨업"),
    ("cyrillic_russian", "Человек-бензопила"),
    ("chinese_simplified", "间谍过家家"),
    ("special_symbols", "Steins;Gate 0 #!"),
    ("empty_query", ""),
]

for _sname, _q in _SEARCH_QUERIES:
    def _make_search_test(q_str):
        async def _test(self):
            db_mock, collections = _make_mock_db()
            user = {"uid": "u_search", "manifest_token": "tok_search"}
            cached_item = {
                "query": q_str.strip().lower(),
                "offset": 0,
                "expires_at": datetime.datetime.utcnow() + datetime.timedelta(hours=1),
                "metas": [
                    {
                        "id": "kitsu:1",
                        "name": "Found Title",
                        "type": "series",
                        "date_val": "2020-01-01",
                        "score": 8.5,
                        "year": "2020",
                        "genres": [],
                        "title_obj": {"canonicalTitle": "Found Title"},
                    }
                ],
            }
            collections["kitsu_search_cache"].find_one.return_value = cached_item if q_str else None
            with (
                patch("app.routes.install_access.lookup_user_key", return_value=(user, "token")),
                patch("app.services.db.db", db_mock),
            ):
                async with self.app.test_client() as tc:
                    encoded_q = urllib.parse.quote(q_str)
                    resp = await tc.get(f"/tok_search/catalog/anime/anisync_search.json?search={encoded_q}")
                self.assertEqual(resp.status_code, 200)
                body = json.loads(await resp.get_data(as_text=True))
                self.assertIsInstance(body.get("metas", []), list)
        return _test
    setattr(TestCatalogsGenresYearsPagination, f"test_search_query_{_sname}", _make_search_test(_q))


# ===========================================================================
# 4. Provider Presets & Title Language Matrix (24 tests)
# ===========================================================================


class TestProviderTitleLanguageMatrix(unittest.TestCase):
    # 5 Provider Presets
    def test_provider_preset_kitsu(self):
        eff = get_effective_meta_providers({"metadata_provider": "kitsu"})
        self.assertEqual(eff["poster"], "kitsu")
        self.assertEqual(eff["backdrop"], "cinemeta")
        self.assertEqual(eff["synopsis"], "kitsu")
        self.assertEqual(eff["airing"], "anilist")

    def test_provider_preset_mal(self):
        eff = get_effective_meta_providers({"metadata_provider": "mal"})
        self.assertEqual(eff["poster"], "mal")
        self.assertEqual(eff["backdrop"], "cinemeta")
        self.assertEqual(eff["synopsis"], "mal")
        self.assertEqual(eff["airing"], "mal")

    def test_provider_preset_tvdb(self):
        eff = get_effective_meta_providers({"metadata_provider": "tvdb"})
        self.assertEqual(eff["poster"], "tvdb")
        self.assertEqual(eff["backdrop"], "tvdb")
        self.assertEqual(eff["synopsis"], "tvdb")
        self.assertEqual(eff["airing"], "anilist")

    def test_provider_preset_anilist(self):
        eff = get_effective_meta_providers({"metadata_provider": "anilist"})
        self.assertEqual(eff["poster"], "anilist")
        self.assertEqual(eff["backdrop"], "cinemeta")
        self.assertEqual(eff["synopsis"], "anilist")
        self.assertEqual(eff["airing"], "anilist")

    def test_provider_preset_invalid_defaults_kitsu(self):
        eff = get_effective_meta_providers({"metadata_provider": "unknown_prov"})
        self.assertEqual(eff["poster"], "kitsu")
        self.assertEqual(eff["synopsis"], "kitsu")

    # 5 Custom Provider Permutations
    def test_custom_provider_perm_1(self):
        eff = get_effective_meta_providers({
            "metadata_provider": "custom",
            "meta_poster_provider": "kitsu",
            "meta_backdrop_provider": "tvdb",
            "meta_synopsis_provider": "mal",
        })
        self.assertEqual(eff["poster"], "kitsu")
        self.assertEqual(eff["backdrop"], "tvdb")
        self.assertEqual(eff["synopsis"], "mal")

    def test_custom_provider_perm_2(self):
        eff = get_effective_meta_providers({
            "metadata_provider": "custom",
            "meta_poster_provider": "anilist",
            "meta_backdrop_provider": "cinemeta",
        })
        self.assertEqual(eff["poster"], "anilist")
        self.assertEqual(eff["backdrop"], "cinemeta")

    def test_custom_provider_perm_3(self):
        eff = get_effective_meta_providers({
            "metadata_provider": "custom",
            "meta_poster_provider": "invalid",
            "meta_backdrop_provider": "invalid",
        })
        self.assertEqual(eff["poster"], "anilist")
        self.assertEqual(eff["backdrop"], "cinemeta")

    def test_custom_provider_perm_4(self):
        eff = get_effective_meta_providers({
            "metadata_provider": "custom",
            "meta_synopsis_provider": "tvdb",
            "meta_airing_provider": "kitsu",
        })
        self.assertEqual(eff["synopsis"], "tvdb")
        self.assertEqual(eff["airing"], "kitsu")

    def test_custom_provider_perm_5(self):
        eff = get_effective_meta_providers({
            "metadata_provider": "custom",
            "meta_poster_provider": "tvdb",
            "meta_backdrop_provider": "fanarttv",
        })
        self.assertEqual(eff["poster"], "tvdb")
        self.assertEqual(eff["backdrop"], "fanarttv")

    # 4 Title Language Tests
    def test_title_language_english(self):
        kitsu = {
            "data": {
                "id": "1",
                "attributes": {
                    "canonicalTitle": "Attack on Titan",
                    "subtype": "tv",
                    "titles": {"en": "Attack on Titan", "en_jp": "Shingeki no Kyojin", "ja_jp": "進撃の巨人"},
                },
            }
        }
        m = map_kitsu_to_stremio(kitsu, "kitsu:1", title_language="english")
        self.assertEqual(m["name"], "Attack on Titan")

    def test_title_language_romaji(self):
        kitsu = {
            "data": {
                "id": "1",
                "attributes": {
                    "canonicalTitle": "Attack on Titan",
                    "subtype": "tv",
                    "titles": {"en": "Attack on Titan", "en_jp": "Shingeki no Kyojin", "ja_jp": "進撃の巨人"},
                },
            }
        }
        m = map_kitsu_to_stremio(kitsu, "kitsu:1", title_language="romaji")
        self.assertEqual(m["name"], "Shingeki no Kyojin")

    def test_title_language_japanese(self):
        kitsu = {
            "data": {
                "id": "1",
                "attributes": {
                    "canonicalTitle": "Attack on Titan",
                    "subtype": "tv",
                    "titles": {"en": "Attack on Titan", "en_jp": "Shingeki no Kyojin", "ja_jp": "進撃の巨人"},
                },
            }
        }
        m = map_kitsu_to_stremio(kitsu, "kitsu:1", title_language="japanese")
        self.assertEqual(m["name"], "進撃の巨人")

    def test_title_language_html_entity_unescaping(self):
        raw_meta = {
            "name": "KonoSuba: God&#039;s Blessing &amp; Specials",
            "description": "Synopsis with &quot;quotes&quot; and &#039;apostrophes&#039;.",
            "videos": [{"title": "Episode 1: God&#039;s Grace", "overview": "Overview with &amp; ampersand"}],
        }
        unescaped = unescape_meta_text(copy.deepcopy(raw_meta))
        self.assertEqual(unescaped["name"], "KonoSuba: God's Blessing & Specials")
        self.assertEqual(unescaped["description"], 'Synopsis with "quotes" and \'apostrophes\'.')
        self.assertEqual(unescaped["videos"][0]["title"], "Episode 1: God's Grace")
        self.assertEqual(unescaped["videos"][0]["overview"], "Overview with & ampersand")

    # 5 ReleaseInfo & Date Tests
    def test_release_info_ongoing_series(self):
        k = {"data": {"id": "1", "attributes": {"canonicalTitle": "Show", "subtype": "tv", "startDate": "2023-01-01"}}}
        m = map_kitsu_to_stremio(k, "kitsu:1")
        self.assertEqual(m.get("releaseInfo"), "2023-")

    def test_release_info_finished_series_multi_year(self):
        k = {"data": {"id": "1", "attributes": {"canonicalTitle": "Show", "subtype": "tv", "startDate": "2013-04-07", "endDate": "2023-11-04"}}}
        m = map_kitsu_to_stremio(k, "kitsu:1")
        self.assertEqual(m.get("releaseInfo"), "2013-2023")

    def test_release_info_same_year_series(self):
        k = {"data": {"id": "1", "attributes": {"canonicalTitle": "Show", "subtype": "tv", "startDate": "2021-04-01", "endDate": "2021-06-25"}}}
        m = map_kitsu_to_stremio(k, "kitsu:1")
        self.assertEqual(m.get("releaseInfo"), "2021")

    def test_release_info_movie(self):
        k = {"data": {"id": "1", "attributes": {"canonicalTitle": "Movie", "subtype": "movie", "startDate": "2016-08-26"}}}
        m = map_kitsu_to_stremio(k, "kitsu:1")
        self.assertEqual(m.get("releaseInfo"), "2016")

    def test_release_info_missing_start_date(self):
        k = {"data": {"id": "1", "attributes": {"canonicalTitle": "No Date", "subtype": "tv"}}}
        m = map_kitsu_to_stremio(k, "kitsu:1")
        self.assertNotIn("releaseInfo", m)  # fixed: omitted instead of an empty string

    # 5 Backdrop Cascade Tests
    def test_backdrop_preference_fanarttv(self):
        sources = {"fanarttv": "https://fanart/bg.jpg", "tvdb": "https://tvdb/bg.jpg"}
        self.assertEqual(pick_backdrop("fanarttv", sources), "https://fanart/bg.jpg")

    def test_backdrop_preference_tvdb(self):
        sources = {"tvdb": "https://tvdb/bg.jpg", "kitsu": "https://kitsu/bg.jpg"}
        self.assertEqual(pick_backdrop("tvdb", sources), "https://tvdb/bg.jpg")

    def test_backdrop_preference_cinemeta(self):
        sources = {"cinemeta": "https://cin/bg.jpg", "kitsu": "https://kitsu/bg.jpg"}
        self.assertEqual(pick_backdrop("cinemeta", sources), "https://cin/bg.jpg")

    def test_backdrop_preference_kitsu(self):
        sources = {"kitsu": "https://kitsu/bg.jpg"}
        self.assertEqual(pick_backdrop("kitsu", sources), "https://kitsu/bg.jpg")

    def test_backdrop_legacy_normalization(self):
        self.assertEqual(normalize_backdrop_pref("anilist"), "tvdb")
        self.assertEqual(normalize_backdrop_pref("fanart"), "cinemeta")
        self.assertEqual(normalize_backdrop_pref("unknown"), "cinemeta")


# ===========================================================================
# 5. Adversarial, Corrupted & Upstream Failure Scenarios
# ===========================================================================


class TestAdverseFailureAndCorruptMatrix(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.app = create_app()

    async def test_pymongo_int64_overflow_in_meta_request(self):
        overflow_id = "999999999999999999999999999999999999"
        async with self.app.test_client() as tc:
            resp = await tc.get(f"/manifest_token/meta/series/kitsu:{overflow_id}.json")
        self.assertEqual(resp.status_code, 200)

    async def test_corrupted_catalog_configs_type_confusion(self):
        corrupt_user = {"uid": "u_corrupt_cfg", "manifest_token": "tok_corrupt_cfg", "catalog_configs": 12345}
        with patch("app.routes.install_access.lookup_user_key", return_value=(corrupt_user, "token")):
            async with self.app.test_client() as tc:
                resp = await tc.get("/tok_corrupt_cfg/catalog/anime/anisync_top_airing.json?audio=all")
        self.assertEqual(resp.status_code, 200)

    def test_iso8601_date_normalization_edge_cases(self):
        self.assertEqual(_normalize_iso_released("2024-01-15"), "2024-01-15T00:00:00Z")
        self.assertEqual(_normalize_iso_released("2024/01/15"), "2024-01-15T00:00:00Z")
        self.assertEqual(_normalize_iso_released("2024-01-15 14:30:00"), "2024-01-15T14:30:00Z")
        self.assertEqual(_normalize_iso_released("2024-01"), "2024-01-01T00:00:00Z")
        self.assertEqual(_normalize_iso_released("2024"), "2024-01-01T00:00:00Z")
        self.assertEqual(_normalize_iso_released("2024-01-15T14:30:00.000Z"), "2024-01-15T14:30:00.000Z")
        self.assertIsNone(_normalize_iso_released("invalid_date"))
        self.assertIsNone(_normalize_iso_released(""))
        self.assertIsNone(_normalize_iso_released(None))
        self.assertIsNone(_normalize_iso_released(12345))

    async def test_upstream_tvdb_http_429_rate_limit_fallback(self):
        kitsu = {"data": {"id": "1", "attributes": {"canonicalTitle": "AoT", "subtype": "tv", "synopsis": "Kitsu fallback"}}}
        anizp = {"mappings": {"thetvdb_id": 267440}}
        db_mock, _ = _make_mock_db()
        user = {"uid": "u1", "manifest_token": "tok_429", "metadata_provider": "tvdb", "metadata_language": "fra"}
        with (
            patch("app.routes.install_access.lookup_user_key", return_value=(user, "token")),
            patch("app.services.db.db", db_mock),
            patch("app.routes.meta.fetch_kitsu_meta", AsyncMock(return_value=kitsu)),
            patch("app.routes.meta.fetch_anizp_metadata", AsyncMock(return_value=anizp)),
            patch("app.services.tvdb.fetch_tvdb_translation", AsyncMock(return_value={})),
            patch("app.services.tvdb.fetch_tvdb_episodes", AsyncMock(return_value=[])),
        ):
            async with self.app.test_client() as tc:
                resp = await tc.get("/tok_429/meta/series/kitsu:1.json")
            self.assertEqual(resp.status_code, 200)
            body = json.loads(await resp.get_data(as_text=True))
            self.assertEqual(body["meta"]["name"], "AoT")

    async def test_upstream_timeout_boundary_under_3s(self):
        kitsu = {"data": {"id": "1", "attributes": {"canonicalTitle": "AoT", "subtype": "tv"}}}
        db_mock, _ = _make_mock_db()
        user = {"uid": "u1", "manifest_token": "tok_slow", "metadata_language": "fra"}

        async def _slow(*args, **kwargs):
            await asyncio.sleep(4.0)
            return {}

        start = time.monotonic()
        with (
            patch("app.routes.install_access.lookup_user_key", return_value=(user, "token")),
            patch("app.services.db.db", db_mock),
            patch("app.routes.meta.fetch_kitsu_meta", AsyncMock(return_value=kitsu)),
            patch("app.routes.meta.fetch_anizp_metadata", side_effect=_slow),
            patch("app.services.tvdb.fetch_tvdb_translation", side_effect=_slow),
        ):
            async with self.app.test_client() as tc:
                resp = await tc.get("/tok_slow/meta/series/kitsu:1.json")
        duration = time.monotonic() - start
        self.assertEqual(resp.status_code, 200)
        self.assertLess(duration, 3.2, f"handle_meta stalled for {duration:.3f}s")

    async def test_cache_privacy_isolation_between_tracker_and_guest(self):
        kitsu = {"data": {"id": "7442", "attributes": {"canonicalTitle": "AoT", "subtype": "tv", "synopsis": "Public synopsis"}}}
        db_mock, _ = _make_mock_db()
        tracker_user = {"uid": "u_track", "manifest_token": "tok_track", "show_tracking_in_synopsis": True}
        guest_user = {"uid": "u_guest", "manifest_token": "tok_guest", "is_guest": True, "show_tracking_in_synopsis": False}

        def _get_user(token, *args, **kwargs):
            return tracker_user if "track" in str(token) else guest_user

        with (
            patch("app.routes.install_access.lookup_user_key", side_effect=lambda key, *a, **k: (_get_user(key), "token")),
            patch("app.services.db.db", db_mock),
            patch("app.routes.meta.fetch_kitsu_meta", AsyncMock(return_value=kitsu)),
            patch("app.routes.meta.fetch_anizp_metadata", AsyncMock(return_value={})),
            patch("app.services.db.get_user_anime_meta_status", return_value={"status": "watching", "progress": 5, "total_episodes": 12, "score": 9}),
        ):
            async with self.app.test_client() as tc:
                r1 = await tc.get("/tok_track/meta/series/kitsu:7442.json")
                r2 = await tc.get("/tok_guest/meta/series/kitsu:7442.json")

            data1 = json.loads(await r1.get_data(as_text=True))
            data2 = json.loads(await r2.get_data(as_text=True))

            self.assertIn("Status: Watching", data1["meta"]["description"])
            self.assertNotIn("Status: Watching", data2["meta"]["description"])

    def test_meta_empty_string_releaseinfo_rendering_artifact(self):
        kitsu = {"data": {"id": "1", "attributes": {"canonicalTitle": "No Date", "subtype": "tv"}}}
        meta = map_kitsu_to_stremio(kitsu, "kitsu:1")
        self.assertNotIn("releaseInfo", meta)  # fixed


if __name__ == "__main__":
    unittest.main()


# Show pages read the shared English-title cache by Kitsu ID; keep these fixture shows independent of it.
_english_title_patches = []


def setUpModule():
    from unittest.mock import patch as _patch

    from unittest.mock import AsyncMock as _AsyncMock

    for target, new in (
        ("app.services.english_titles.read_english_titles_cache", lambda *_a, **_k: {}),
        ("app.services.english_titles.save_english_title", lambda *_a, **_k: None),
        ("app.routes.meta.anilist_english_title", _AsyncMock(return_value=None)),
    ):
        patcher = _patch(target, new)
        patcher.start()
        _english_title_patches.append(patcher)


def tearDownModule():
    while _english_title_patches:
        _english_title_patches.pop().stop()
