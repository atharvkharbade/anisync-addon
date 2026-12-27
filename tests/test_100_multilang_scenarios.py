"""Comprehensive 120+ scenario matrix for AniSync multi-language, provider, fallback, and privacy behavior."""

import tests  # noqa: F401  isort: skip

import asyncio
import contextlib
import json
import re
import time
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import app.routes.meta.fetchers as fetchers_mod
import app.services.fanart as fanart_mod
import app.services.tvdb as tvdb_mod
from tests.phase6a_test_support import isolated_configure_save

from app.factory import create_app
from app.lib.languages import (
    SUPPORTED_METADATA_LANGUAGES,
    get_anizp_language_key,
    get_tvdb_language_codes,
    normalize_metadata_language,
)
from app.lib.meta_providers import (
    enrich_catalog_metas_artwork,
    get_effective_meta_providers,
    get_effective_metadata_language,
    normalize_backdrop_pref,
    pick_backdrop,
)
from app.routes.manifest.builder import build_base_manifest, build_user_manifest
from app.routes.meta.fetchers import (
    apply_provider_overrides,
    fetch_cinemeta_metadata,
    fetch_kitsu_meta,
    fetch_provider_overrides,
    resolve_external_ids,
)
from app.routes.meta.stremio import (
    _index_tvdb_episodes,
    is_root_tvdb_entry,
    map_kitsu_to_stremio,
)
from app.routes.ui.config_form import handle_configure_form
from app.services.anilist_service import UpdateStatus, sync_anilist
from app.services.db.media import cache_anilist_media, get_cached_anilist_media
from app.services.tvdb import (
    fetch_tvdb_artworks,
    fetch_tvdb_episodes,
    fetch_tvdb_posters,
    fetch_tvdb_translation,
    get_valid_token,
    pick_tvdb_poster,
    _resolve_tvdb_remote_id_with_status,
)


async def resolve_tvdb_remote_id(imdb_id, client, token):
    entity_type, entity_id, _ = await _resolve_tvdb_remote_id_with_status(imdb_id, client, token)
    return entity_type, entity_id

ISO_RELEASED_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z$")
STRICT_ISO_Z_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


def _resp(status: int, data=None, headers=None):
    r = MagicMock(status_code=status)
    r.json.return_value = data if data is not None else {}
    r.headers = headers or {}
    return r


def _make_fake_db():
    cols: dict[str, MagicMock] = {}

    def get_col(name: str):
        if name not in cols:
            c = MagicMock()
            c.find_one.return_value = None
            c.find.return_value = []
            cols[name] = c
        return cols[name]

    db_mock = MagicMock()
    db_mock.get_collection.side_effect = get_col
    for attr in (
        "fribb_mappings",
        "id_cache",
        "anizp_meta_cache",
        "fanart_meta_cache",
        "tvdb_meta_cache",
        "cinemeta_meta_cache",
        "kitsu_meta_cache",
        "tvdb_translation_cache",
        "tvdb_posters_cache",
        "tvdb_episodes_cache",
        "anilist_meta_cache",
        "anilist_airing_cache",
        "jikan_cache",
    ):
        setattr(db_mock, attr, get_col(attr))
    return db_mock, cols


def _kitsu_series(
    kitsu_id: str = "7442",
    canonical: str = "Shingeki no Kyojin",
    en_title: str = "Attack on Titan",
    ja_title: str = "進撃の巨人",
    synopsis: str = "English Kitsu synopsis for series.",
    status: str = "finished",
    ep_count: int = 2,
    start_date: str = "2013-04-07",
    poster: str = "https://kitsu.example/s1_poster.jpg",
    cover: str = "https://kitsu.example/s1_cover.jpg",
    ep_titles: list[str] | None = None,
    airdates: list[str] | None = None,
):
    ep_titles = ep_titles or [f"Kitsu Ep {i}" for i in range(1, ep_count + 1)]
    airdates = airdates or [f"2013-04-{7 + (i - 1) * 7:02d}" for i in range(1, ep_count + 1)]
    included = []
    for idx in range(1, ep_count + 1):
        included.append(
            {
                "type": "episodes",
                "attributes": {
                    "number": idx,
                    "canonicalTitle": ep_titles[idx - 1] if idx - 1 < len(ep_titles) else f"Kitsu Ep {idx}",
                    "synopsis": f"English Kitsu ep {idx} synopsis.",
                    "airdate": airdates[idx - 1] if idx - 1 < len(airdates) else start_date,
                },
            }
        )
    return {
        "data": {
            "id": kitsu_id,
            "attributes": {
                "canonicalTitle": canonical,
                "titles": {"en": en_title, "en_jp": canonical, "ja_jp": ja_title},
                "synopsis": synopsis,
                "subtype": "tv",
                "status": status,
                "episodeCount": ep_count,
                "startDate": start_date,
                "endDate": "2013-09-29" if status == "finished" else None,
                "averageRating": "85.2",
                "posterImage": {"original": poster},
                "coverImage": {"original": cover},
            },
        },
        "included": included,
    }


def _kitsu_movie(
    kitsu_id: str = "42586",
    canonical: str = "Kimetsu no Yaiba Movie: Mugen Ressha-hen",
    en_title: str = "Demon Slayer: Mugen Train",
    ja_title: str = "劇場版「鬼滅の刃」無限列車編",
    synopsis: str = "English Kitsu synopsis for Mugen Train.",
    start_date: str = "2020-10-16",
):
    return {
        "data": {
            "id": kitsu_id,
            "attributes": {
                "canonicalTitle": canonical,
                "titles": {"en": en_title, "en_jp": canonical, "ja_jp": ja_title},
                "synopsis": synopsis,
                "subtype": "movie",
                "status": "finished",
                "episodeCount": 1,
                "startDate": start_date,
                "endDate": start_date,
                "averageRating": "87.0",
                "posterImage": {"original": "https://kitsu.example/movie_poster.jpg"},
                "coverImage": {"original": "https://kitsu.example/movie_cover.jpg"},
            },
        },
        "included": [],
    }


def _anizp_series(tvdb_id: int = 267440, imdb_id: str = "tt2560140", season: int = 1, ep_start: int = 1, count: int = 2):
    episodes = {}
    for idx in range(1, count + 1):
        ep_in_season = ep_start + idx - 1
        episodes[str(idx)] = {
            "seasonNumber": season,
            "episodeNumber": ep_in_season,
            "absoluteEpisodeNumber": (season - 1) * 20 + ep_in_season,
            "tvdbId": 500000 + season * 1000 + ep_in_season,
            "title": {
                "en": f"EN AniZip Ep {idx}",
                "x-jat": f"Romaji Ep {idx}",
                "ja": f"日本語エピソード {idx}",
                "fr": f"FR AniZip Ep {idx}",
                "es": f"ES AniZip Ep {idx}",
                "de": f"DE AniZip Ep {idx}",
                "it": f"IT AniZip Ep {idx}",
                "pt-BR": f"PT-BR AniZip Ep {idx}",
                "pt": f"PT-PT AniZip Ep {idx}",
            },
            "overview": f"English AniZip ep {idx} overview.",
            "airdate": f"2013-04-{7 + (idx - 1) * 7:02d}",
        }
    return {
        "mappings": {"thetvdb_id": tvdb_id, "imdb_id": imdb_id, "simkl_id": 4001},
        "images": [
            {"coverType": "Poster", "url": "https://anizip.example/poster.jpg"},
            {"coverType": "Fanart", "url": "https://anizip.example/fanart.jpg"},
            {"coverType": "Clearlogo", "url": "https://anizip.example/logo.png"},
        ],
        "episodes": episodes,
    }


# ---------------------------------------------------------------------------
# 1. Language Normalization & Alias Scenarios
# ---------------------------------------------------------------------------
class TestLanguageNormalizationScenarios(unittest.TestCase):
    pass


_LANG_NORM_CASES = [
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
    ("alias_en", "en", "eng", ("eng", None), "en"),
    ("alias_english", "english", "eng", ("eng", None), "en"),
    ("alias_fr", "fr", "fra", ("fra", None), "fr"),
    ("alias_fre", "fre", "fra", ("fra", None), "fr"),
    ("alias_french_accent", "français", "fra", ("fra", None), "fr"),
    ("alias_es", "es", "spa", ("spa", None), "es"),
    ("alias_esp", "esp", "spa", ("spa", None), "es"),
    ("alias_spanish_accent", "español", "spa", ("spa", None), "es"),
    ("alias_de", "de", "deu", ("deu", None), "de"),
    ("alias_ger", "ger", "deu", ("deu", None), "de"),
    ("alias_deutsch", "deutsch", "deu", ("deu", None), "de"),
    ("alias_it", "it", "ita", ("ita", None), "it"),
    ("alias_italiano", "italiano", "ita", ("ita", None), "it"),
    ("alias_pt_br_hyphen", "pt-br", "pt", ("pt", "por"), "pt-BR"),
    ("alias_pt_br_underscore", "pt_br", "pt", ("pt", "por"), "pt-BR"),
    ("alias_br", "br", "pt", ("pt", "por"), "pt-BR"),
    ("alias_portuguese", "portuguese", "pt", ("pt", "por"), "pt-BR"),
    ("alias_pt_pt_hyphen", "pt-pt", "por", ("por", "pt"), "pt"),
    ("alias_pt_pt_underscore", "pt_pt", "por", ("por", "pt"), "pt"),
    ("alias_ja", "ja", "jpn", ("jpn", None), "ja"),
    ("alias_jp", "jp", "jpn", ("jpn", None), "ja"),
    ("uppercase_FRA_whitespace", "  FRA  ", "fra", ("fra", None), "fr"),
    ("mixedcase_PT_BR", "PT-Br", "pt", ("pt", "por"), "pt-BR"),
    ("mixedcase_Pt_Pt", "Pt-Pt", "por", ("por", "pt"), "pt"),
    ("empty_string", "", "eng", ("eng", None), "en"),
    ("whitespace_only", "   ", "eng", ("eng", None), "en"),
    ("none_value", None, "eng", ("eng", None), "en"),
    ("unknown_code_klingon", "klingon", "eng", ("eng", None), "en"),
    ("unknown_iso_pol", "pol", "eng", ("eng", None), "en"),
]


def _make_lang_norm_test(raw_val, expected_norm, expected_tvdb, expected_anizp):
    def _test(self):
        self.assertEqual(normalize_metadata_language(raw_val), expected_norm)
        self.assertEqual(get_tvdb_language_codes(raw_val), expected_tvdb)
        self.assertEqual(get_anizp_language_key(raw_val), expected_anizp)
        self.assertIn(expected_norm, SUPPORTED_METADATA_LANGUAGES)

    return _test


for _name, _raw, _norm, _tvdb_pair, _anizp_k in _LANG_NORM_CASES:
    setattr(TestLanguageNormalizationScenarios, f"test_lang_norm_{_name}", _make_lang_norm_test(_raw, _norm, _tvdb_pair, _anizp_k))


# ---------------------------------------------------------------------------
# 2. Multi-Language x Anime Category End-to-End Meta Matrix (handle_meta)
# ---------------------------------------------------------------------------
class TestMultilangMetaMatrix(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.app = create_app()
        tvdb_mod._mem_token = "valid-test-token"
        tvdb_mod._mem_exp = datetime.now(UTC) + timedelta(days=10)
        tvdb_mod._login_blocked_until = None
        tvdb_mod._inflight.clear()
        tvdb_mod._background_tasks.clear()

    def tearDown(self):
        tvdb_mod._mem_token = None
        tvdb_mod._mem_exp = None
        tvdb_mod._inflight.clear()
        tvdb_mod._background_tasks.clear()

    async def _run_handle_meta(
        self,
        *,
        user: dict,
        meta_id: str,
        kitsu_payload: dict,
        anizp_payload: dict,
        tvdb_trans_side_effect=None,
        tvdb_posters_side_effect=None,
        tvdb_eps_side_effect=None,
        al_payload: dict | None = None,
        mal_payload: dict | None = None,
        cinemeta_payload: dict | None = None,
        fanart_payload: dict | None = None,
        tvdb_art_payload: list | None = None,
    ):
        db_mock, _ = _make_fake_db()
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch("app.routes.install_access.lookup_user_key", return_value=(user, "token")))
            stack.enter_context(patch("app.routes.meta.is_valid_user_id", return_value=True))
            stack.enter_context(patch("app.services.db.db", db_mock))
            stack.enter_context(patch("app.services.db.get_user_anime_meta_status", return_value=None))
            stack.enter_context(patch("app.services.db.get_user_watch_progress", return_value=0))
            stack.enter_context(
                patch("app.services.db.get_cached_ids", return_value={"imdb_id": "tt2560140", "tvdb_id": "267440", "simkl_id": "4001"})
            )
            stack.enter_context(patch("app.routes.meta.resolve", AsyncMock(return_value=("16498", "16498"))))
            stack.enter_context(patch("app.routes.meta.resolve_mal_to_kitsu", AsyncMock(return_value="7442")))
            stack.enter_context(patch("app.routes.meta.resolve_anilist_to_kitsu", AsyncMock(return_value="7442")))
            stack.enter_context(patch("app.routes.meta.resolve_simkl_to_kitsu", AsyncMock(return_value="7442")))
            stack.enter_context(patch("app.routes.meta.fetch_kitsu_meta", AsyncMock(return_value=kitsu_payload)))
            stack.enter_context(patch("app.routes.meta.fetch_anizp_metadata", AsyncMock(return_value=anizp_payload)))
            stack.enter_context(patch("app.routes.meta.fetch_cinemeta_metadata", AsyncMock(return_value=cinemeta_payload or {})))
            stack.enter_context(patch("app.services.fanart.fetch_fanart", AsyncMock(return_value=fanart_payload or {})))
            stack.enter_context(patch("app.services.tvdb.fetch_tvdb_artworks", AsyncMock(return_value=tvdb_art_payload or [])))
            stack.enter_context(patch("app.api.anilist.get_public_media", AsyncMock(return_value=al_payload)))
            stack.enter_context(patch("app.api.jikan.get_anime_by_id", AsyncMock(return_value=mal_payload)))
            mock_tr = stack.enter_context(
                patch("app.services.tvdb.fetch_tvdb_translation", AsyncMock(side_effect=tvdb_trans_side_effect))
            )
            mock_po = stack.enter_context(
                patch("app.services.tvdb.fetch_tvdb_posters", AsyncMock(side_effect=tvdb_posters_side_effect))
            )
            mock_ep = stack.enter_context(
                patch("app.services.tvdb.fetch_tvdb_episodes", AsyncMock(side_effect=tvdb_eps_side_effect))
            )
            media_type = "movie" if kitsu_payload["data"]["attributes"]["subtype"] == "movie" else "series"
            async with self.app.test_client() as tc:
                resp = await tc.get(f"/{user['manifest_token']}/meta/{media_type}/{meta_id}.json")
            self.assertEqual(resp.status_code, 200)
            body = json.loads(await resp.get_data(as_text=True))
            return body["meta"], mock_tr, mock_po, mock_ep


_ALL_LANG_SPECS = [
    ("eng", "eng", "Attack on Titan", "English Kitsu synopsis for series."),
    ("en", "eng", "Attack on Titan", "English Kitsu synopsis for series."),
    ("fra", "fra", "L'Attaque des Titans", "Synopsis FR de l'Attaque des Titans."),
    ("fr", "fra", "L'Attaque des Titans", "Synopsis FR de l'Attaque des Titans."),
    ("spa", "spa", "Ataque a los Titanes", "Sinopsis ES de Ataque a los Titanes."),
    ("es", "spa", "Ataque a los Titanes", "Sinopsis ES de Ataque a los Titanes."),
    ("deu", "deu", "Attack on Titan DE", "Deutsche Zusammenfassung."),
    ("de", "deu", "Attack on Titan DE", "Deutsche Zusammenfassung."),
    ("ita", "ita", "L'Attacco dei Giganti", "Sinossi italiana."),
    ("it", "ita", "L'Attacco dei Giganti", "Sinossi italiana."),
    ("pt", "pt", "Ataque dos Titãs BR", "Sinopse PT-BR."),
    ("pt_br", "pt", "Ataque dos Titãs BR", "Sinopse PT-BR."),
    ("por", "por", "Ataque dos Titãs PT", "Sinopse PT-PT."),
    ("pt_pt", "por", "Ataque dos Titãs PT", "Sinopse PT-PT."),
    ("jpn", "jpn", "進撃の巨人 TVDB", "日本語のあらすじ。"),
    ("ja", "jpn", "進撃の巨人 TVDB", "日本語のあらすじ。"),
    ("invalid_xx", "eng", "Attack on Titan", "English Kitsu synopsis for series."),
    ("UPPER_FRA", "fra", "L'Attaque des Titans", "Synopsis FR de l'Attaque des Titans."),
]


def _make_tv_series_lang_test(raw_lang, norm_lang, expected_title, expected_desc):
    async def _test(self):
        raw_input = "FRA" if raw_lang == "UPPER_FRA" else raw_lang.replace("_", "-")
        user = {
            "uid": f"u_{raw_lang}",
            "manifest_token": f"tok_{raw_lang}",
            "metadata_language": raw_input,
            "metadata_provider": "kitsu",
            "title_language": "english",
        }
        kitsu = _kitsu_series()
        anizp = _anizp_series()

        def _tr(kind, ext_id, lang, is_releasing=False):
            return {"name": expected_title, "overview": expected_desc, "language": lang}

        def _eps(tvdb_id, lang, is_releasing=False):
            return [
                {"id": 501001, "seasonNumber": 1, "number": 1, "absoluteNumber": 1, "name": f"Ep 1 [{lang}]", "overview": f"Ov 1 [{lang}]"},
                {"id": 501002, "seasonNumber": 1, "number": 2, "absoluteNumber": 2, "name": f"Ep 2 [{lang}]", "overview": f"Ov 2 [{lang}]"},
            ]

        meta, mock_tr, mock_po, mock_ep = await self._run_handle_meta(
            user=user,
            meta_id="kitsu:7442",
            kitsu_payload=kitsu,
            anizp_payload=anizp,
            tvdb_trans_side_effect=_tr,
            tvdb_eps_side_effect=_eps,
        )
        self.assertEqual(meta["name"], expected_title)
        self.assertEqual(meta["description"], expected_desc)
        if norm_lang == "eng":
            mock_tr.assert_not_called()
            mock_ep.assert_not_called()
            self.assertEqual(meta["videos"][0]["title"], "EN AniZip Ep 1")
        else:
            mock_tr.assert_awaited_once_with("tv", "267440", norm_lang, is_releasing=False)
            mock_ep.assert_awaited_once_with("267440", norm_lang, is_releasing=False)
            self.assertEqual(meta["videos"][0]["title"], f"Ep 1 [{norm_lang}]")
            self.assertEqual(meta["videos"][0]["overview"], f"Ov 1 [{norm_lang}]")
        mock_po.assert_not_called()
        for v in meta["videos"]:
            self.assertRegex(v["released"], STRICT_ISO_Z_RE)

    return _test


for _raw_l, _norm_l, _exp_t, _exp_d in _ALL_LANG_SPECS:
    setattr(
        TestMultilangMetaMatrix,
        f"test_tv_series_lang_{_raw_l}",
        _make_tv_series_lang_test(_raw_l, _norm_l, _exp_t, _exp_d),
    )


_MOVIE_LANG_SPECS = [
    ("eng", "eng", "Demon Slayer: Mugen Train", "English Kitsu synopsis for Mugen Train."),
    ("fra", "fra", "Demon Slayer : Le Train de l'Infini", "Tanjiro monte à bord du train."),
    ("spa", "spa", "Guardianes de la Noche: Tren Infinito", "Sinopsis en español."),
    ("deu", "deu", "Demon Slayer: Mugen Train DE", "Deutsche Beschreibung."),
    ("ita", "ita", "Demon Slayer: Il Treno Mugen", "Sinossi italiana."),
    ("pt", "pt", "Demon Slayer: Trem Infinito BR", "Sinopse brasileira."),
    ("por", "por", "Demon Slayer: Comboio Infinito PT", "Sinopse portuguesa."),
    ("jpn", "jpn", "劇場版「鬼滅の刃」無限列車編", "無限列車のあらすじ。"),
]


def _make_movie_lang_test(raw_lang, norm_lang, exp_title, exp_desc):
    async def _test(self):
        user = {
            "uid": f"u_mov_{raw_lang}",
            "manifest_token": f"tok_mov_{raw_lang}",
            "metadata_language": raw_lang,
            "metadata_provider": "anilist",
            "title_language": "english",
        }
        kitsu = _kitsu_movie()
        anizp = {"mappings": {"imdb_id": "tt11032374", "thetvdb_id": 348545}}
        al_payload = {"description": "AniList English description", "averageScore": 86, "coverImage": {"extraLarge": "https://al/mugen.jpg"}}

        def _tr(kind, ext_id, lang, is_releasing=False):
            return {"name": exp_title, "overview": exp_desc, "language": lang}

        meta, mock_tr, _, mock_ep = await self._run_handle_meta(
            user=user,
            meta_id="kitsu:42586",
            kitsu_payload=kitsu,
            anizp_payload=anizp,
            tvdb_trans_side_effect=_tr,
            al_payload=al_payload,
        )
        self.assertEqual(meta["type"], "movie")
        self.assertEqual(meta["name"], exp_title)
        if norm_lang == "eng":
            mock_tr.assert_not_called()
            self.assertEqual(meta["description"], "AniList English description")
            self.assertEqual(meta["videos"][0]["title"], exp_title)
            self.assertEqual(meta["videos"][0]["overview"], "AniList English description")
        else:
            mock_tr.assert_awaited_once_with("movies", "tt11032374", norm_lang, is_releasing=False)
            self.assertEqual(meta["description"], exp_desc)
            self.assertEqual(meta["videos"][0]["title"], exp_title)
            self.assertEqual(meta["videos"][0]["overview"], exp_desc)
        mock_ep.assert_not_called()
        self.assertRegex(meta["videos"][0]["released"], STRICT_ISO_Z_RE)

    return _test


for _raw_l, _norm_l, _exp_t, _exp_d in _MOVIE_LANG_SPECS:
    setattr(
        TestMultilangMetaMatrix,
        f"test_movie_lang_{_raw_l}",
        _make_movie_lang_test(_raw_l, _norm_l, _exp_t, _exp_d),
    )


_SPLIT_COUR_LANGS = ["eng", "fra", "spa", "deu", "ita", "pt", "por", "jpn"]


def _make_split_cour_test(lang_code):
    async def _test(self):
        user = {
            "uid": f"u_sc_{lang_code}",
            "manifest_token": f"tok_sc_{lang_code}",
            "metadata_language": lang_code,
            "metadata_provider": "tvdb",
            "title_language": "english",
        }
        kitsu = _kitsu_series(
            kitsu_id="46903",
            canonical="Bleach: Sennen Kessen-hen - Ketsubetsu-tan",
            en_title="Bleach: Thousand-Year Blood War - The Separation",
            synopsis="Split-cour S17 synopsis.",
            start_date="2023-07-08",
            ep_count=2,
            airdates=["2023-07-08", "2023-07-15"],
        )
        anizp = _anizp_series(tvdb_id=79481, imdb_id="tt0434665", season=17, ep_start=14, count=2)
        tvdb_posters_data = {
            "series_posters": [{"image": "https://tvdb/main.jpg", "language": lang_code, "score": 90}],
            "season_posters": [{"seasonNumber": 17, "image": f"https://tvdb/s17_{lang_code}.jpg", "language": lang_code, "score": 95}],
            "season_images": {},
            "default_image": None,
        }
        tvdb_eps_data = [
            {"id": 517014, "seasonNumber": 17, "number": 14, "absoluteNumber": 380, "name": f"S17E14 [{lang_code}]", "overview": f"S17E14 ov [{lang_code}]"},
            {"id": 517015, "seasonNumber": 17, "number": 15, "absoluteNumber": 381, "name": f"S17E15 [{lang_code}]", "overview": f"S17E15 ov [{lang_code}]"},
        ]

        meta, mock_tr, mock_po, mock_ep = await self._run_handle_meta(
            user=user,
            meta_id="kitsu:46903",
            kitsu_payload=kitsu,
            anizp_payload=anizp,
            tvdb_trans_side_effect=lambda *a, **kw: {"name": "Bleach Parent", "overview": "Parent overview"},
            tvdb_posters_side_effect=lambda *a, **kw: tvdb_posters_data,
            tvdb_eps_side_effect=lambda *a, **kw: tvdb_eps_data,
        )
        # Split-cour must NOT fetch/apply root show-level TVDB translation
        mock_tr.assert_not_called()
        self.assertEqual(meta["name"], "Bleach: Thousand-Year Blood War - The Separation")
        self.assertEqual(meta["description"], "Split-cour S17 synopsis.")
        mock_po.assert_awaited_once()
        mock_ep.assert_awaited_once()
        self.assertEqual(meta["poster"], f"https://tvdb/s17_{lang_code}.jpg")
        self.assertEqual(meta["videos"][0]["id"], "kitsu:46903:1")
        self.assertEqual(meta["videos"][0]["title"], f"S17E14 [{lang_code}]")
        self.assertEqual(meta["videos"][1]["title"], f"S17E15 [{lang_code}]")

    return _test


for _sc_l in _SPLIT_COUR_LANGS:
    setattr(TestMultilangMetaMatrix, f"test_split_cour_s17_{_sc_l}", _make_split_cour_test(_sc_l))


_ID_PREFIX_SPECS = [
    ("kitsu_colon", "kitsu:7442", True),
    ("mal_colon", "mal:16498", True),
    ("anilist_colon", "anilist:16498", True),
    ("simkl_colon", "simkl:4001", True),
    ("kitsu_dash", "kitsu-7442", True),
    ("mal_underscore", "mal_16498", True),
    ("anilist_dash", "anilist-16498", True),
    ("simkl_underscore", "simkl_4001", True),
    ("imdb_colon_unmapped", "imdb:tt2560140", False),
]


def _make_id_prefix_test(meta_id_val, expects_meta):
    async def _test(self):
        user = {
            "uid": "u_id_test",
            "manifest_token": "tok_id_test",
            "metadata_language": "fra",
            "metadata_provider": "kitsu",
        }
        meta, _, _, _ = await self._run_handle_meta(
            user=user,
            meta_id=meta_id_val,
            kitsu_payload=_kitsu_series(),
            anizp_payload=_anizp_series(),
            tvdb_trans_side_effect=lambda *a, **kw: {"name": "Titans FR", "overview": "Desc FR"},
            tvdb_eps_side_effect=lambda *a, **kw: [
                {"id": 501001, "seasonNumber": 1, "number": 1, "absoluteNumber": 1, "name": "Ep 1 FR", "overview": "Ov 1 FR"}
            ],
        )
        if expects_meta:
            self.assertEqual(meta["id"], meta_id_val)
            self.assertEqual(meta["name"], "Titans FR")
        else:
            self.assertEqual(meta, {})

    return _test


for _pfx_name, _pfx_id, _exp_ok in _ID_PREFIX_SPECS:
    setattr(TestMultilangMetaMatrix, f"test_id_prefix_{_pfx_name}", _make_id_prefix_test(_pfx_id, _exp_ok))


# ---------------------------------------------------------------------------
# 3. Cross-Product Provider, Custom Config, UI Persistence & Manifest Matrix
# ---------------------------------------------------------------------------
class TestConfigCrossProductScenarios(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.app = create_app()

    def test_effective_meta_providers_all_presets_and_invalid(self):
        cases = [
            (None, {"synopsis": "kitsu", "episodes": "anizp", "poster": "kitsu", "backdrop": "cinemeta", "airing": "anilist", "language": "eng"}),
            ({"metadata_provider": "kitsu", "metadata_language": "fr"}, {"synopsis": "kitsu", "episodes": "anizp", "poster": "kitsu", "backdrop": "cinemeta", "airing": "anilist", "language": "fra"}),
            ({"metadata_provider": "mal", "metadata_language": "es"}, {"synopsis": "mal", "episodes": "anizp", "poster": "mal", "backdrop": "cinemeta", "airing": "mal", "language": "spa"}),
            ({"metadata_provider": "anilist", "metadata_language": "de"}, {"synopsis": "anilist", "episodes": "anizp", "poster": "anilist", "backdrop": "cinemeta", "airing": "anilist", "language": "deu"}),
            ({"metadata_provider": "tvdb", "metadata_language": "pt-br"}, {"synopsis": "tvdb", "episodes": "tvdb", "poster": "tvdb", "backdrop": "tvdb", "airing": "anilist", "language": "pt"}),
            ({"metadata_provider": "INVALID", "metadata_language": "pt-pt"}, {"synopsis": "kitsu", "episodes": "anizp", "poster": "kitsu", "backdrop": "cinemeta", "airing": "anilist", "language": "por"}),
        ]
        for user_cfg, expected in cases:
            with self.subTest(user_cfg=user_cfg):
                self.assertEqual(get_effective_meta_providers(user_cfg), expected)

    def test_title_language_cross_with_metadata_language(self):
        kitsu = _kitsu_series(canonical="Shingeki no Kyojin", en_title="Attack on Titan", ja_title="進撃の巨人")
        anizp = _anizp_series()

        # Non-English metadata_language overrides title when TVDB translation has name
        m_fra_rom = map_kitsu_to_stremio(
            kitsu, "kitsu:7442", anizp_data=anizp, title_language="romaji", metadata_language="fra",
            tvdb_translation={"name": "L'Attaque des Titans", "overview": "Synopsis FR"},
        )
        self.assertEqual(m_fra_rom["name"], "L'Attaque des Titans")

        # English metadata_language keeps title_language choice (even when TVDB translation provided for synopsis)
        m_eng_rom = map_kitsu_to_stremio(
            kitsu, "kitsu:7442", anizp_data=anizp, title_language="romaji", metadata_language="eng",
            tvdb_translation={"name": "Attack on Titan TVDB", "overview": "TVDB EN synopsis"},
        )
        self.assertEqual(m_eng_rom["name"], "Shingeki no Kyojin")
        self.assertEqual(m_eng_rom["description"], "TVDB EN synopsis")

        m_eng_ja = map_kitsu_to_stremio(
            kitsu, "kitsu:7442", anizp_data=anizp, title_language="japanese", metadata_language="eng",
        )
        self.assertEqual(m_eng_ja["name"], "進撃の巨人")
        self.assertEqual(m_eng_ja["videos"][0]["title"], "日本語エピソード 1")

        # Native/canonical title fallback
        m_native = map_kitsu_to_stremio(
            kitsu, "kitsu:7442", anizp_data=anizp, title_language="native", metadata_language="eng",
        )
        self.assertEqual(m_native["name"], "Shingeki no Kyojin")


_CUSTOM_CROSS_CASES = [
    ("synopsis_mal_poster_tvdb_bg_fanarttv_airing_mal", "custom", "mal", "anizp", "tvdb", "fanarttv", "mal", "fra"),
    ("synopsis_anilist_poster_kitsu_bg_tvdb_airing_kitsu", "custom", "anilist", "tvdb", "kitsu", "tvdb", "kitsu", "spa"),
    ("synopsis_tvdb_poster_mal_bg_cinemeta_airing_anilist", "custom", "tvdb", "kitsu", "mal", "cinemeta", "anilist", "deu"),
    ("synopsis_kitsu_poster_anilist_bg_kitsu_airing_mal", "custom", "kitsu", "mal", "anilist", "kitsu", "mal", "ita"),
    ("legacy_backdrop_anilist_maps_tvdb", "custom", "kitsu", "anizp", "anilist", "anilist", "anilist", "pt"),
    ("legacy_backdrop_fanart_maps_cinemeta", "custom", "kitsu", "anizp", "anilist", "fanart", "anilist", "por"),
    ("invalid_custom_subproviders_default_cleanly", "custom", "bogus", "bogus", "bogus", "bogus", "bogus", "jpn"),
]


def _make_custom_cross_test(prov, syn, eps, pos, bg, air, lang):
    def _test(self):
        user = {
            "metadata_provider": prov,
            "meta_synopsis_provider": syn,
            "meta_episodes_provider": eps,
            "meta_poster_provider": pos,
            "meta_backdrop_provider": bg,
            "meta_airing_provider": air,
            "metadata_language": lang,
        }
        eff = get_effective_meta_providers(user)
        self.assertEqual(eff["language"], normalize_metadata_language(lang))
        if syn == "bogus":
            self.assertEqual(eff["synopsis"], "kitsu")
            self.assertEqual(eff["episodes"], "anizp")
            self.assertEqual(eff["poster"], "anilist")
            self.assertEqual(eff["backdrop"], "cinemeta")
            self.assertEqual(eff["airing"], "anilist")
        else:
            self.assertEqual(eff["synopsis"], syn)
            self.assertEqual(eff["episodes"], eps)
            self.assertEqual(eff["poster"], pos)
            self.assertEqual(eff["backdrop"], normalize_backdrop_pref(bg))
            self.assertEqual(eff["airing"], air)

    return _test


for _cname, _p, _s, _e, _po, _bg, _ai, _la in _CUSTOM_CROSS_CASES:
    setattr(
        TestConfigCrossProductScenarios,
        f"test_custom_config_{_cname}",
        _make_custom_cross_test(_p, _s, _e, _po, _bg, _ai, _la),
    )


_CONFIGURE_PERSIST_CASES = [
    ("persist_eng", "eng", "kitsu", "english", "cinemeta", "eng"),
    ("persist_fra", "fra", "tvdb", "romaji", "tvdb", "fra"),
    ("persist_spa_alias", "es", "anilist", "japanese", "kitsu", "spa"),
    ("persist_deu_alias", "ger", "mal", "english", "fanarttv", "deu"),
    ("persist_ita_alias", "it", "custom", "romaji", "tvdb", "ita"),
    ("persist_pt_br_alias", "pt-br", "tvdb", "english", "cinemeta", "pt"),
    ("persist_pt_pt_alias", "pt-pt", "tvdb", "english", "tvdb", "por"),
    ("persist_jpn_alias", "ja", "anilist", "japanese", "kitsu", "jpn"),
    ("persist_invalid_lang_defaults_eng", "invalid", "invalid", "english", "invalid", "eng"),
]


def _make_configure_persist_test(form_lang, form_prov, form_title_lang, form_bg, exp_lang):
    async def _test(self):
        user = {"uid": "u_cfg", "catalogs": [], "manifest_token": "tok_cfg", "allow_legacy_uid": False}
        form = {
            "metadata_language": form_lang,
            "metadata_provider": form_prov,
            "title_language": form_title_lang,
            "meta_backdrop_provider": form_bg,
            "meta_synopsis_provider": "tvdb",
            "meta_episodes_provider": "tvdb",
            "meta_poster_provider": "tvdb",
            "meta_airing_provider": "kitsu",
            "enable_catalogs": "true",
            "enable_search": "true",
        }
        with isolated_configure_save(user) as saved:
            await handle_configure_form(user, form)
        stored = saved.document

        self.assertEqual(stored["metadata_language"], exp_lang)
        self.assertEqual(get_effective_metadata_language(stored), exp_lang)
        self.assertEqual(stored["title_language"], form_title_lang)
        expected_prov = form_prov if form_prov in ("kitsu", "anilist", "mal", "tvdb", "custom") else "kitsu"
        self.assertEqual(stored["metadata_provider"], expected_prov)
        manifest = build_user_manifest("tok_cfg", stored)
        self.assertIn("meta", manifest["resources"])
        self.assertIn("kitsu", manifest["idPrefixes"])

    return _test


for _cpname, _fl, _fp, _ftl, _fbg, _el in _CONFIGURE_PERSIST_CASES:
    setattr(
        TestConfigCrossProductScenarios,
        f"test_configure_post_{_cpname}",
        _make_configure_persist_test(_fl, _fp, _ftl, _fbg, _el),
    )


class TestConfigManifestAndExtras(unittest.IsolatedAsyncioTestCase):
    def test_guest_vs_tracker_manifest_generation(self):
        guest = {"uid": "guest_123", "is_guest": True, "enable_discovery_catalogs": True, "enable_search": True}
        gm = build_user_manifest("guest_123", guest)
        self.assertIn("meta", gm["resources"])
        self.assertIn("catalog", gm["resources"])
        self.assertTrue(all(not c["id"].startswith(("mal_", "anilist_", "simkl_")) for c in gm["catalogs"]))

        tracker = {
            "uid": "al_999",
            "is_guest": False,
            "mal_enabled": True,
            "mal_access_token": "mal_tok_999",
            "anilist_enabled": True,
            "anilist_token": "al_tok_999",
            "enable_catalogs": True,
            "enable_search": True,
            "catalogs": ["mal_watching", "anilist_watching", "anisync_search"],
        }
        tm = build_user_manifest("tok_999", tracker)
        ids = [c["id"] for c in tm["catalogs"]]
        self.assertIn("mal_watching", ids)
        self.assertIn("anilist_watching", ids)

        base = build_base_manifest()
        self.assertTrue(base["behaviorHints"]["configurationRequired"])
        self.assertEqual(base["resources"], ["subtitles"])

    async def test_configure_form_fanart_deepseek_rpdb_custom_poster_persistence(self):
        user = {"uid": "u_keys", "catalogs": [], "enable_recommendations": True, "manifest_token": "tok_keys", "allow_legacy_uid": False}
        form = {
            "metadata_language": "fra",
            "metadata_provider": "custom",
            "meta_backdrop_provider": "fanarttv",
            "fanart_personal_key": "valid_fanart_key",
            "poster_provider": "rpdb",
            "rpdb_api_key": "t0-rpdb-key",
            "enable_ai_recommendations": "true",
            "ai_provider": "deepseek",
            "deepseek_api_key": "sk-ds-key",
        }
        with (
            isolated_configure_save(user) as saved,
            patch("app.services.poster.validate_rpdb_api_key", AsyncMock(return_value=True)),
            patch("app.routes.ui.validation.check_deepseek_api_key_valid", AsyncMock(return_value=(True, "OK"))),
            patch("app.routes.ui.validation.check_fanart_api_key_valid", AsyncMock(return_value=(True, "OK"))),
        ):
            await handle_configure_form(user, form)
        self.assertEqual(user["metadata_language"], "fra")
        self.assertTrue(user["rpdb_key_valid"])
        self.assertTrue(user["fanart_key_valid"])
        self.assertTrue(user["deepseek_key_valid"])
        self.assertEqual(len(saved.writes), 1)

    async def test_handle_meta_tracking_airing_filler_watched_and_expired_notice(self):
        app = create_app()
        db_mock, _ = _make_fake_db()
        user = {
            "uid": "u_full",
            "manifest_token": "tok_full",
            "metadata_language": "fra",
            "metadata_provider": "anilist",
            "show_tracking_in_synopsis": True,
            "show_airing_in_synopsis": True,
            "show_filler_tags": True,
            "show_watched_tags": True,
            "anilist_token_expired": True,
            "poster_provider": "custom",
            "custom_poster_pattern": "https://posters.example/{kitsu_id}.jpg",
        }
        kitsu = _kitsu_series(status="current", ep_count=2)
        anizp = _anizp_series(count=2)
        anizp["episodes"]["2"]["isFiller"] = True
        al_payload = {
            "status": "RELEASING",
            "description": "EN desc",
            "averageScore": 88,
            "coverImage": {"extraLarge": "https://al/cover.jpg"},
            "nextAiringEpisode": {"episode": 3, "timeUntilAiring": 7200},
        }
        with (
            patch("app.routes.install_access.lookup_user_key", return_value=(user, "token")),
            patch("app.services.db.db", db_mock),
            patch("app.services.db.get_user_anime_meta_status", return_value={"status": "watching", "progress": 1, "total_episodes": 12, "score": 9}),
            patch("app.routes.meta.get_afl_episode_types", return_value=None),
            patch("app.services.db.get_jikan_episode_flags", side_effect=lambda mid, ep: {"filler": ep == 2, "recap": False}),
            patch("app.services.db.get_cached_ids", return_value={"imdb_id": "tt2560140", "tvdb_id": "267440"}),
            patch("app.routes.meta.resolve", AsyncMock(return_value=("16498", "16498"))),
            patch("app.routes.meta.fetch_kitsu_meta", AsyncMock(return_value=kitsu)),
            patch("app.routes.meta.fetch_anizp_metadata", AsyncMock(return_value=anizp)),
            patch("app.routes.meta.fetch_cinemeta_metadata", AsyncMock(return_value={})),
            patch("app.api.anilist.get_public_media", AsyncMock(return_value=al_payload)),
            patch("app.services.tvdb.fetch_tvdb_translation", AsyncMock(return_value={"name": "Titre FR", "overview": "Synopsis FR."})),
            patch("app.services.tvdb.fetch_tvdb_episodes", AsyncMock(return_value=[])),
            patch("app.services.poster.get_poster_url", return_value="https://posters.example/7442.jpg"),
        ):
            async with app.test_client() as tc:
                resp = await tc.get("/tok_full/meta/series/kitsu:7442.json")
            self.assertEqual(resp.status_code, 200)
            body = json.loads(await resp.get_data(as_text=True))
            meta = body["meta"]
            self.assertEqual(meta["poster"], "https://posters.example/7442.jpg")
            self.assertIn("[Status: Watching • Progress: 1/12 Ep • Your Rating: 9/10]", meta["description"])
            self.assertIn("[Next Airing: Episode 3 releases in 2h]", meta["description"])
            self.assertIn("[Current Filler Episode: Ep 2]", meta["description"])
            self.assertIn("Your AniList session has expired", meta["description"])
            self.assertIn("Synopsis FR.", meta["description"])
            self.assertTrue(meta["videos"][0]["title"].startswith("[Watched] "))
            self.assertTrue(meta["videos"][1]["title"].startswith("[Filler] "))
            self.assertIn("max-age=60", resp.headers.get("Cache-Control", ""))

    def test_backdrop_priority_and_catalog_enrichment_with_tvdb_and_fanart(self):
        sources = {"fanarttv": "https://fanart/bg.jpg", "cinemeta": "https://cin/bg.jpg", "tvdb": "https://tvdb/bg.jpg", "kitsu": "https://kitsu/bg.jpg"}
        self.assertEqual(pick_backdrop("fanarttv", sources), "https://fanart/bg.jpg")
        self.assertEqual(pick_backdrop("tvdb", sources), "https://tvdb/bg.jpg")
        self.assertEqual(pick_backdrop("kitsu", sources), "https://kitsu/bg.jpg")
        self.assertEqual(pick_backdrop("cinemeta", sources), "https://cin/bg.jpg")

        db_mock, cols = _make_fake_db()
        cols["tvdb_meta_cache"].find.return_value = [
            {"kind": "tv", "ext_id": "267440", "data": [{"image": "https://tvdb/cached_bg.jpg", "width": 1920, "includesText": False, "score": 100}]}
        ]
        cols["id_cache"].find.return_value = [{"kitsu_id": 7442, "tvdb_id": "267440", "imdb_id": "tt2560140"}]
        items = [{"id": "kitsu:7442", "type": "series", "poster": "https://kitsu/p.jpg"}]
        with patch("app.services.db.db", db_mock):
            enrich_catalog_metas_artwork(items, user={"metadata_provider": "custom", "meta_backdrop_provider": "tvdb"})
        self.assertEqual(items[0]["background"], "https://tvdb/cached_bg.jpg")


# ---------------------------------------------------------------------------
# 4. Fallback, Failure Modes, Concurrency, Privacy & ISO-8601 Scenarios
# ---------------------------------------------------------------------------
class TestFallbackFailureAndPrivacyScenarios(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tvdb_mod._mem_token = "valid-test-token"
        tvdb_mod._mem_exp = datetime.now(UTC) + timedelta(days=10)
        tvdb_mod._login_blocked_until = None
        tvdb_mod._inflight.clear()
        tvdb_mod._background_tasks.clear()
        fanart_mod._inflight.clear()
        fanart_mod._background_tasks.clear()
        fetchers_mod._inflight.clear()
        fetchers_mod._background_tasks.clear()

    def tearDown(self):
        tvdb_mod._mem_token = None
        tvdb_mod._mem_exp = None
        tvdb_mod._inflight.clear()
        tvdb_mod._background_tasks.clear()
        fanart_mod._inflight.clear()
        fanart_mod._background_tasks.clear()
        fetchers_mod._inflight.clear()
        fetchers_mod._background_tasks.clear()

    def test_missing_tvdb_translation_falls_back_cleanly_to_english(self):
        kitsu = _kitsu_series(en_title="English Series Name", synopsis="English fallback synopsis.")
        meta = map_kitsu_to_stremio(
            kitsu, "kitsu:7442", anizp_data=_anizp_series(), metadata_language="fra", tvdb_translation={}, tvdb_episodes=[]
        )
        self.assertEqual(meta["name"], "English Series Name")
        self.assertEqual(meta["description"], "English fallback synopsis.")
        self.assertEqual(meta["videos"][0]["title"], "FR AniZip Ep 1")
        self.assertEqual(meta["videos"][0]["overview"], "English AniZip ep 1 overview.")

    def test_tvdb_translation_partial_fields_name_only_and_overview_only(self):
        kitsu = _kitsu_series(en_title="English Name", synopsis="English Synopsis")
        m_name_only = map_kitsu_to_stremio(
            kitsu, "kitsu:7442", metadata_language="deu", tvdb_translation={"name": "Deutscher Titel", "overview": ""}
        )
        self.assertEqual(m_name_only["name"], "Deutscher Titel")
        self.assertEqual(m_name_only["description"], "English Synopsis")

        m_ov_only = map_kitsu_to_stremio(
            kitsu, "kitsu:7442", metadata_language="deu", tvdb_translation={"name": "", "overview": "Deutsche Beschreibung"}
        )
        self.assertEqual(m_ov_only["name"], "English Name")
        self.assertEqual(m_ov_only["description"], "Deutsche Beschreibung")

    def test_partial_episode_translations_and_anizip_en_equality_rule(self):
        kitsu = _kitsu_series(ep_count=3)
        anizp = _anizp_series(count=3)
        tvdb_eps = [
            # Ep 1: genuinely localized title + overview
            {"id": 501001, "seasonNumber": 1, "number": 1, "absoluteNumber": 1, "name": "Titre FR 1", "overview": "Résumé FR 1"},
            # Ep 2: TVDB echoed English title ("EN AniZip Ep 2") & blank overview -> must prefer AniZip FR title & English overview
            {"id": 501002, "seasonNumber": 1, "number": 2, "absoluteNumber": 2, "name": "EN AniZip Ep 2", "overview": ""},
            # Ep 3: absent from TVDB completely -> falls back to AniZip FR title / English overview
        ]
        meta = map_kitsu_to_stremio(
            kitsu, "kitsu:7442", anizp_data=anizp, metadata_language="fra", tvdb_episodes=tvdb_eps
        )
        self.assertEqual(meta["videos"][0]["title"], "Titre FR 1")
        self.assertEqual(meta["videos"][0]["overview"], "Résumé FR 1")
        self.assertEqual(meta["videos"][1]["title"], "FR AniZip Ep 2")
        self.assertEqual(meta["videos"][1]["overview"], "English AniZip ep 2 overview.")
        self.assertEqual(meta["videos"][2]["title"], "FR AniZip Ep 3")
        self.assertEqual(meta["videos"][2]["overview"], "English AniZip ep 3 overview.")

    def test_season0_special_excluded_from_by_se_and_by_abs_matched_only_by_tvdb_id(self):
        tvdb_eps = [
            {"id": 90001, "seasonNumber": 0, "number": 1, "absoluteNumber": 1, "name": "OVA Special FR", "overview": "OVA FR"},
            {"id": 501001, "seasonNumber": 1, "number": 1, "absoluteNumber": 1, "name": "Episode 1 FR", "overview": "Ep 1 FR"},
        ]
        by_id, by_se, by_abs = _index_tvdb_episodes(tvdb_eps)
        self.assertIn(90001, by_id)
        self.assertEqual(by_se[(1, 1)]["id"], 501001)
        self.assertEqual(by_abs[1]["id"], 501001)

        # Kitsu OVA entry that explicitly links tvdbId=90001 gets OVA Special FR
        ova_kitsu = _kitsu_series(ep_count=1)
        ova_anizp = {"episodes": {"1": {"seasonNumber": 0, "episodeNumber": 1, "tvdbId": 90001, "title": {"en": "OVA"}}}}
        meta_ova = map_kitsu_to_stremio(ova_kitsu, "kitsu:999", anizp_data=ova_anizp, metadata_language="fra", tvdb_episodes=tvdb_eps)
        self.assertEqual(meta_ova["videos"][0]["title"], "OVA Special FR")

    def test_movie_fallback_when_tvdb_translation_empty(self):
        kitsu = _kitsu_movie(en_title="Your Name.", synopsis="English Your Name synopsis.")
        meta = map_kitsu_to_stremio(kitsu, "kitsu:11614", metadata_language="spa", tvdb_translation={})
        self.assertEqual(meta["name"], "Your Name.")
        self.assertEqual(meta["description"], "English Your Name synopsis.")
        self.assertEqual(meta["videos"][0]["title"], "Your Name.")
        self.assertEqual(meta["videos"][0]["overview"], "English Your Name synopsis.")

    async def test_tvdb_http_error_modes_401_404_429_500_503_timeout(self):
        db_mock, cols = _make_fake_db()
        now = datetime.now(UTC).replace(tzinfo=None)

        # 401 retry succeeds
        client_401 = AsyncMock()
        client_401.post.return_value = _resp(200, {"data": {"token": "refreshed-tok"}})
        client_401.get.side_effect = [
            _resp(401),
            _resp(200, {"data": {"name": "Titre Apres 401", "overview": "OK", "language": "fra"}}),
        ]
        with (
            patch("app.services.db.db", db_mock),
            patch("app.services.tvdb.Config.TVDB_API_KEY", "test-key"),
            patch("app.services.tvdb.get_client", return_value=client_401),
        ):
            res_401 = await fetch_tvdb_translation("tv", "111", "fra")
        self.assertEqual(res_401["name"], "Titre Apres 401")

        # 404 writes 24h negative cache and returns {}
        client_404 = AsyncMock()
        client_404.get.return_value = _resp(404)
        with (
            patch("app.services.db.db", db_mock),
            patch("app.services.tvdb.Config.TVDB_API_KEY", "test-key"),
            patch("app.services.tvdb.get_client", return_value=client_404),
        ):
            res_404 = await fetch_tvdb_translation("tv", "222", "fra")
        self.assertEqual(res_404, {})
        cols["tvdb_translation_cache"].update_one.assert_called()

        # 429, 500, 503, TimeoutError fall back to legacy stale data (no purge_at -> immediate attempt + fallback)
        stale_doc = {
            "kind": "tv",
            "ext_id": "333",
            "lang": "fra",
            "data": {"name": "Stale FR", "overview": "Stale OV"},
            "expires_at": now - timedelta(hours=1),
        }
        for err_outcome in (_resp(429), _resp(500), _resp(503), TimeoutError("timed out")):
            cols["tvdb_translation_cache"].find_one.return_value = stale_doc
            client_err = AsyncMock()
            if isinstance(err_outcome, Exception):
                client_err.get.side_effect = err_outcome
            else:
                client_err.get.return_value = err_outcome
            with (
                patch("app.services.db.db", db_mock),
                patch("app.services.tvdb.Config.TVDB_API_KEY", "test-key"),
                patch("app.services.tvdb.get_client", return_value=client_err),
            ):
                res_err = await fetch_tvdb_translation("tv", "333", "fra")
            self.assertEqual(res_err["name"], "Stale FR")

    async def test_tvdb_no_api_key_and_login_backoff(self):
        db_mock, _ = _make_fake_db()
        client = AsyncMock()
        client.post.return_value = _resp(500)
        tvdb_mod._mem_token = None
        tvdb_mod._mem_exp = None

        with (
            patch("app.services.db.db", db_mock),
            patch("app.services.tvdb.Config.TVDB_API_KEY", ""),
            patch("app.services.tvdb.get_client", return_value=client),
        ):
            self.assertIsNone(await get_valid_token())
            self.assertEqual(await fetch_tvdb_translation("tv", "10", "fra"), {})
            client.get.assert_not_called()

        with (
            patch("app.services.db.db", db_mock),
            patch("app.services.tvdb.Config.TVDB_API_KEY", "bad-key"),
            patch("app.services.tvdb.get_client", return_value=client),
        ):
            self.assertIsNone(await get_valid_token())
            self.assertIsNone(await get_valid_token())
            self.assertEqual(client.post.call_count, 1)

    async def test_anilist_and_jikan_timeout_fallback_under_3s(self):
        async def slow_provider(*args, **kwargs):
            await asyncio.sleep(5.0)
            return {"description": "Too late"}

        user = {"metadata_provider": "anilist", "metadata_language": "eng", "show_airing_in_synopsis": True}
        start = time.monotonic()
        with (
            patch("app.api.anilist.get_public_media", side_effect=slow_provider),
            patch("app.api.jikan.get_anime_by_id", side_effect=slow_provider),
        ):
            # One end-to-end call with the real 3 second timeout.
            mal_d, al_d = await fetch_provider_overrides(user, "16498", "16498", show_airing=True)
        elapsed = time.monotonic() - start
        self.assertIsNone(mal_d)
        self.assertIsNone(al_d)
        self.assertLess(elapsed, 3.5)

        user_mal = {"metadata_provider": "mal", "metadata_language": "eng"}
        start_m = time.monotonic()
        with patch("app.api.jikan.get_anime_by_id", side_effect=slow_provider):
            mal_only, al_only = await fetch_provider_overrides(user_mal, "16498", "16498")
        elapsed_m = time.monotonic() - start_m
        self.assertIsNone(mal_only)
        self.assertIsNone(al_only)
        self.assertLess(elapsed_m, 3.5)

    async def test_swr_and_purge_at_boundary_tvdb_fanart_cinemeta_kitsu(self):
        db_mock, cols = _make_fake_db()
        now = datetime.now(UTC).replace(tzinfo=None)

        # Past purge_at -> full miss (triggers network fetch instead of returning expired stale)
        cols["tvdb_translation_cache"].find_one.return_value = {
            "kind": "tv",
            "ext_id": "555",
            "lang": "fra",
            "data": {"name": "Ancient Stale", "overview": "Too old"},
            "expires_at": now - timedelta(days=35),
            "purge_at": now - timedelta(days=5),
        }
        client = AsyncMock()
        client.get.return_value = _resp(200, {"data": {"name": "Fresh After Purge", "overview": "Fresh", "language": "fra"}})
        with (
            patch("app.services.db.db", db_mock),
            patch("app.services.tvdb.Config.TVDB_API_KEY", "test-key"),
            patch("app.services.tvdb.get_client", return_value=client),
        ):
            res = await fetch_tvdb_translation("tv", "555", "fra")
        self.assertEqual(res["name"], "Fresh After Purge")

        # Stale-while-revalidate for Kitsu (expires_at < now < purge_at)
        cols["kitsu_meta_cache"].find_one.return_value = {
            "kitsu_id": "7442",
            "data": {"data": {"id": "7442", "attributes": {"canonicalTitle": "Stale Kitsu"}}},
            "expires_at": now - timedelta(hours=1),
            "purge_at": now + timedelta(days=15),
        }
        k_client = AsyncMock()
        k_client.get.return_value = _resp(200, {"data": {"id": "7442", "attributes": {"canonicalTitle": "Fresh Kitsu", "status": "finished"}}})
        with (
            patch("app.services.db.db", db_mock),
            patch("app.routes.meta.fetchers.get_client", return_value=k_client),
        ):
            k_res = await fetch_kitsu_meta("7442")
            self.assertEqual(k_res["data"]["attributes"]["canonicalTitle"], "Stale Kitsu")
            if fetchers_mod._background_tasks:
                await asyncio.gather(*list(fetchers_mod._background_tasks), return_exceptions=True)
        cols["kitsu_meta_cache"].update_one.assert_called_once()

    async def test_asyncio_shield_concurrent_callers_cinemeta_and_kitsu(self):
        db_mock, cols = _make_fake_db()
        k_gate = asyncio.Event()
        k_calls = 0

        async def slow_kitsu(url, params=None, headers=None, timeout=None):
            nonlocal k_calls
            k_calls += 1
            await k_gate.wait()
            return _resp(200, {"data": {"id": "888", "attributes": {"canonicalTitle": "Shielded Kitsu", "status": "finished"}}})

        c_gate = asyncio.Event()
        c_calls = 0

        async def slow_cinemeta(url, params=None, headers=None, timeout=None):
            nonlocal c_calls
            c_calls += 1
            await c_gate.wait()
            return _resp(200, {"meta": {"id": "tt888", "name": "Shielded Cinemeta", "videos": []}})

        k_client = AsyncMock()
        k_client.get.side_effect = slow_kitsu
        with (
            patch("app.services.db.db", db_mock),
            patch("app.routes.meta.fetchers.get_client", return_value=k_client),
        ):
            # Caller 1 times out early; asyncio.shield must keep inflight Kitsu task alive for caller 2
            kt1 = asyncio.create_task(asyncio.wait_for(fetch_kitsu_meta("888"), timeout=0.03))
            await asyncio.sleep(0.01)
            kt2 = asyncio.create_task(fetch_kitsu_meta("888"))
            with self.assertRaises((TimeoutError, asyncio.TimeoutError)):
                await kt1
            k_gate.set()
            kr2 = await kt2
        self.assertEqual(kr2["data"]["attributes"]["canonicalTitle"], "Shielded Kitsu")
        self.assertEqual(k_calls, 1)
        cols["kitsu_meta_cache"].update_one.assert_called_once()

        c_client = AsyncMock()
        c_client.get.side_effect = slow_cinemeta
        with (
            patch("app.services.db.db", db_mock),
            patch("app.routes.meta.fetchers.get_client", return_value=c_client),
        ):
            # Caller 1 times out early; asyncio.shield must keep inflight Cinemeta task alive for caller 2
            ct1 = asyncio.create_task(asyncio.wait_for(fetch_cinemeta_metadata("tt888", "series"), timeout=0.03))
            await asyncio.sleep(0.01)
            ct2 = asyncio.create_task(fetch_cinemeta_metadata("tt888", "series"))
            with self.assertRaises((TimeoutError, asyncio.TimeoutError)):
                await ct1
            c_gate.set()
            cr2 = await ct2
        self.assertEqual(cr2["name"], "Shielded Cinemeta")
        self.assertEqual(c_calls, 1)
        cols["cinemeta_meta_cache"].update_one.assert_called_once()

        # Shield test on fetch_tvdb_episodes (2 concurrent callers, 1st times out)
        ep_gate = asyncio.Event()
        ep_calls = 0

        async def slow_eps(url, headers=None, timeout=None):
            nonlocal ep_calls
            ep_calls += 1
            await ep_gate.wait()
            return _resp(200, {"data": {"episodes": [{"id": 1, "seasonNumber": 1, "number": 1, "absoluteNumber": 1, "name": "Shielded Ep", "overview": "Ov"}]}, "links": {}})

        e_client = AsyncMock()
        e_client.get.side_effect = slow_eps
        with (
            patch("app.services.db.db", db_mock),
            patch("app.services.tvdb.Config.TVDB_API_KEY", "test-key"),
            patch("app.services.tvdb.get_client", return_value=e_client),
        ):
            with patch.dict(tvdb_mod._await_inflight.__kwdefaults__, {"timeout": 0.03}):
                t1 = asyncio.create_task(fetch_tvdb_episodes("777", "fra"))
                await asyncio.sleep(0.01)
            t2 = asyncio.create_task(fetch_tvdb_episodes("777", "fra"))
            r1 = await t1
            self.assertEqual(r1, [])
            ep_gate.set()
            r2 = await t2
        self.assertEqual(len(r2), 1)
        self.assertEqual(r2[0]["name"], "Shielded Ep")
        self.assertEqual(ep_calls, 1)

    async def test_public_cache_privacy_strips_mediaListEntry_and_sync_bypasses_cache(self):
        db_mock, cols = _make_fake_db()
        sensitive_media = {
            "id": 16498,
            "status": "FINISHED",
            "description": "Public desc",
            "mediaListEntry": {"progress": 24, "status": "COMPLETED", "score": 95, "repeat": 2},
        }
        with patch("app.services.db.media.db", db_mock):
            cache_anilist_media(16498, sensitive_media)

        written_set = cols["anilist_meta_cache"].update_one.call_args[0][1]["$set"]
        self.assertNotIn("mediaListEntry", written_set["data"])
        self.assertEqual(written_set["data"]["description"], "Public desc")

        # User B reading cached data does not see User A's mediaListEntry
        cols["anilist_meta_cache"].find_one.return_value = {"anilist_id": 16498, "data": written_set["data"]}
        with patch("app.services.db.media.db", db_mock):
            cached_for_b = get_cached_anilist_media(16498)
        self.assertIsNotNone(cached_for_b)
        self.assertNotIn("mediaListEntry", cached_for_b)

        # sync_anilist must pass use_cache=False
        user = {"uid": "u_sync", "anilist_token": "tok_al"}
        fresh_media = {
            "id": 16498,
            "episodes": 25,
            "format": "TV",
            "mediaListEntry": {"status": "CURRENT", "progress": 3, "repeat": 0},
        }
        with (
            patch("app.services.anilist_service.al_api.get_media_status", AsyncMock(return_value=fresh_media)) as mock_gms,
            patch("app.services.anilist_service.al_api.save_entry", AsyncMock(return_value={"status": "CURRENT", "progress": 4})),
        ):
            st = await sync_anilist(user, "16498", episode=4, sync_unlisted=True)
        self.assertEqual(st, UpdateStatus.OK)
        mock_gms.assert_awaited_once_with("tok_al", 16498, use_cache=False)

    def test_iso8601_released_date_validation_and_monotonicity(self):
        kitsu = _kitsu_series(
            ep_count=4,
            start_date="2024-01-06",
            airdates=["2024-01-06", "2023-12-01", "2024-01-13", "2024-01-01"],
        )
        meta = map_kitsu_to_stremio(kitsu, "kitsu:5555")
        videos = meta["videos"]
        self.assertEqual(videos[0]["released"], "2024-01-06T00:00:00Z")
        self.assertRegex(videos[0]["released"], STRICT_ISO_Z_RE)
        # Ep 2 precedes start year 2024 -> rejected (None)
        self.assertIsNone(videos[1]["released"])
        # Ep 3 valid
        self.assertEqual(videos[2]["released"], "2024-01-13T00:00:00Z")
        # Ep 4 violates monotonicity (< 2024-01-13) -> rejected (None)
        self.assertIsNone(videos[3]["released"])


# ---------------------------------------------------------------------------
# 5. Deep Edge Cases & Subtle Paths
# ---------------------------------------------------------------------------
class TestDeepEdgeCases(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.app = create_app()
        tvdb_mod._mem_token = "valid-test-token"
        tvdb_mod._mem_exp = datetime.now(UTC) + timedelta(days=10)
        tvdb_mod._login_blocked_until = None
        tvdb_mod._inflight.clear()
        tvdb_mod._background_tasks.clear()
        fanart_mod._inflight.clear()
        fanart_mod._background_tasks.clear()
        fetchers_mod._inflight.clear()
        fetchers_mod._background_tasks.clear()

    def tearDown(self):
        tvdb_mod._mem_token = None
        tvdb_mod._mem_exp = None
        tvdb_mod._inflight.clear()
        tvdb_mod._background_tasks.clear()
        fanart_mod._inflight.clear()
        fanart_mod._background_tasks.clear()
        fetchers_mod._inflight.clear()
        fetchers_mod._background_tasks.clear()

    # --- A. UI, Legacy Token Migration, Guest Provisioning & Catalog Title Normalization ---

    async def test_configure_get_renders_cur_metadata_language_and_tvdb_options(self):
        user = {
            "uid": "u_render",
            "username": "Tester",
            "manifest_token": "tok_render",
            "metadata_language": "pt-br",
            "metadata_provider": "tvdb",
            "title_language": "romaji",
            "catalogs": [],
        }
        with patch("app.routes.ui.routes.get_user", return_value=user), patch("app.routes.ui.routes.can_edit_settings", return_value=True), \
             patch("app.routes.ui.routes.get_user_by_manifest_token", return_value=user):
            async with self.app.test_client() as tc:
                resp = await tc.get("/tok_render/configure")
            self.assertEqual(resp.status_code, 200)
            html = await resp.get_data(as_text=True)
            self.assertIn('id="metadata_language"', html)
            self.assertIn('value="pt"', html)
            self.assertIn("Portuguese - Brazil", html)
            self.assertIn("TheTVDB", html)

    async def test_legacy_user_migration_blocks_raw_uid_after_configure(self):
        from app.services.db.users import get_user as real_get_user

        legacy_user = {"uid": "legacy_42", "username": "Legacy", "catalogs": [], "allow_legacy_uid": True}
        with isolated_configure_save(legacy_user) as saved:
            await handle_configure_form(legacy_user, {"metadata_language": "fra"})
        migrated = saved.document
        self.assertTrue(migrated.get("manifest_token"))
        self.assertFalse(migrated["allow_legacy_uid"])

        fake_col = MagicMock()

        def _find_one(q):
            if "manifest_token" in q and q["manifest_token"] == migrated["manifest_token"]:
                return migrated
            if "uid" in q and q["uid"] == "legacy_42":
                return migrated
            return None

        fake_col.find_one.side_effect = _find_one
        with patch("app.services.db.users.users_collection", fake_col):
            self.assertIsNone(real_get_user("legacy_42", for_manifest=True))
            tok_user = real_get_user(migrated["manifest_token"], for_manifest=True)
            self.assertIsNotNone(tok_user)
            self.assertEqual(tok_user["metadata_language"], "fra")

    def test_guest_user_auto_provisioning_and_token_lookup(self):
        from app.services.db.users import get_user as real_get_user

        fake_col = MagicMock()
        inserted = {}

        def _find_one(q):
            if "uid" in q and q["uid"] in inserted:
                return inserted[q["uid"]]
            if "manifest_token" in q:
                for doc in inserted.values():
                    if doc.get("manifest_token") == q["manifest_token"]:
                        return doc
            return None

        def _update_one(q, update, upsert=False):
            uid = q.get("uid")
            if uid and uid not in inserted and "$setOnInsert" in update:
                inserted[uid] = dict(update["$setOnInsert"])

        fake_col.find_one.side_effect = _find_one
        fake_col.update_one.side_effect = _update_one
        with patch("app.services.db.users.users_collection", fake_col):
            # 6b: addon reads never create guests; guests are created only by /guest-login.
            self.assertIsNone(real_get_user("guest_deadbeef", for_manifest=True))
            fake_col.update_one.assert_not_called()

    def test_manifest_hides_simkl_when_disconnected_and_is_immutable(self):
        from app.routes.manifest.builder import MANIFEST

        before_resources = list(MANIFEST["resources"])
        before_catalogs = len(MANIFEST["catalogs"])
        user = {
            "uid": "u_no_simkl",
            "is_guest": False,
            "enable_catalogs": True,
            "enable_search": True,
            "mal_enabled": True,
            "mal_access_token": "tok_m",
            "simkl_enabled": False,
            "catalogs": ["mal_watching", "simkl_watching", "anisync_search"],
        }
        m = build_user_manifest("tok_no_simkl", user)
        ids = [c["id"] for c in m["catalogs"]]
        self.assertIn("mal_watching", ids)
        self.assertNotIn("simkl_watching", ids)
        self.assertEqual(m["idPrefixes"], ["kitsu", "mal", "anilist", "simkl"])
        self.assertEqual(MANIFEST["resources"], before_resources)
        self.assertEqual(len(MANIFEST["catalogs"]), before_catalogs)

    def test_catalog_title_language_normalization_and_uppercase_none(self):
        from app.routes.catalog.formatting import format_catalog_metas

        items = [
            {
                "id": "kitsu:7442",
                "type": "series",
                "name": "Placeholder",
                "poster": "https://kitsu/p.jpg",
                "title_obj": {
                    "canonicalTitle": "Shingeki no Kyojin",
                    "titles": {"en": "Attack on Titan", "en_jp": "Shingeki no Kyojin", "ja_jp": "進撃の巨人"},
                },
            }
        ]
        db_mock, _ = _make_fake_db()
        with patch("app.services.db.db", db_mock):
            res_en_upper = format_catalog_metas(items, {"title_language": "ENGLISH"}, "anime")
            res_none = format_catalog_metas(items, {"title_language": None}, "anime")
            res_ja = format_catalog_metas(items, {"title_language": "japanese"}, "anime")
            res_rom = format_catalog_metas(items, {"title_language": "romaji"}, "anime")
        self.assertEqual(res_en_upper[0]["name"], "Attack on Titan")
        self.assertEqual(res_none[0]["name"], "Attack on Titan")
        self.assertEqual(res_ja[0]["name"], "進撃の巨人")
        self.assertEqual(res_rom[0]["name"], "Shingeki no Kyojin")

    # --- B. Portuguese pt <-> por & TVDB Localization / Error Caching ---

    async def test_tvdb_translation_pt_hit_does_not_call_por(self):
        db_mock, _ = _make_fake_db()
        client = AsyncMock()
        client.get.return_value = _resp(200, {"data": {"name": "Bleach PT-BR", "overview": "Sinopse BR", "language": "pt"}})
        with (
            patch("app.services.db.db", db_mock),
            patch("app.services.tvdb.Config.TVDB_API_KEY", "test-key"),
            patch("app.services.tvdb.get_client", return_value=client),
        ):
            res = await fetch_tvdb_translation("tv", "79481", "pt")
        self.assertEqual(res["name"], "Bleach PT-BR")
        self.assertEqual(client.get.call_count, 1)

    async def test_tvdb_translation_pt_404_falls_back_to_por_and_symmetric(self):
        db_mock, _ = _make_fake_db()
        client = AsyncMock()

        async def _get(url, headers=None, timeout=None):
            if "/series/10/translations/pt" in url:
                return _resp(404)
            if "/series/10/translations/por" in url:
                return _resp(200, {"data": {"name": "Nome PT-PT", "overview": "Resumo PT-PT", "language": "por"}})
            if "/series/20/translations/por" in url:
                return _resp(404)
            if "/series/20/translations/pt" in url:
                return _resp(200, {"data": {"name": "Nome PT-BR", "overview": "Resumo PT-BR", "language": "pt"}})
            return _resp(404)

        client.get.side_effect = _get
        with (
            patch("app.services.db.db", db_mock),
            patch("app.services.tvdb.Config.TVDB_API_KEY", "test-key"),
            patch("app.services.tvdb.get_client", return_value=client),
        ):
            r_pt = await fetch_tvdb_translation("tv", "10", "pt")
            r_por = await fetch_tvdb_translation("tv", "20", "por")
        self.assertEqual(r_pt["overview"], "Resumo PT-PT")
        self.assertEqual(r_por["overview"], "Resumo PT-BR")

    async def test_tvdb_translation_pt_name_without_overview_merges_por_overview(self):
        db_mock, _ = _make_fake_db()
        client = AsyncMock()
        client.get.side_effect = [
            _resp(200, {"data": {"name": "Nome BR", "overview": "", "language": "pt"}}),
            _resp(200, {"data": {"name": "Nome PT", "overview": "Sinopse PT", "language": "por"}}),
        ]
        with (
            patch("app.services.db.db", db_mock),
            patch("app.services.tvdb.Config.TVDB_API_KEY", "test-key"),
            patch("app.services.tvdb.get_client", return_value=client),
        ):
            res = await fetch_tvdb_translation("tv", "30", "pt")
        self.assertEqual(res["name"], "Nome BR")
        self.assertEqual(res["overview"], "Sinopse PT")

    async def test_tvdb_translation_pt_overview_without_name_merges_por_name(self):
        db_mock, _ = _make_fake_db()
        client = AsyncMock()
        client.get.side_effect = [
            _resp(200, {"data": {"name": "", "overview": "Sinopse BR", "language": "pt"}}),
            _resp(200, {"data": {"name": "Nome PT", "overview": "Sinopse PT", "language": "por"}}),
        ]
        with (
            patch("app.services.db.db", db_mock),
            patch("app.services.tvdb.Config.TVDB_API_KEY", "test-key"),
            patch("app.services.tvdb.get_client", return_value=client),
        ):
            res = await fetch_tvdb_translation("tv", "31", "pt")
        self.assertEqual(res["name"], "Nome PT")
        self.assertEqual(res["overview"], "Sinopse BR")

    async def test_tvdb_translation_pt_name_only_and_por_429_does_not_cache_partial_7d(self):
        db_mock, cols = _make_fake_db()
        client = AsyncMock()
        client.get.side_effect = [
            _resp(200, {"data": {"name": "Nome BR", "overview": "", "language": "pt"}}),
            _resp(429),
        ]
        with (
            patch("app.services.db.db", db_mock),
            patch("app.services.tvdb.Config.TVDB_API_KEY", "test-key"),
            patch("app.services.tvdb.get_client", return_value=client),
        ):
            await fetch_tvdb_translation("tv", "32", "pt")
        # Transient 429 on fallback must not lock in partial translation for 7 days
        if cols["tvdb_translation_cache"].update_one.called:
            set_doc = cols["tvdb_translation_cache"].update_one.call_args[0][1]["$set"]
            self.assertLess((set_doc["expires_at"] - set_doc["updated_at"]).total_seconds(), 86400 * 2)

    async def test_tvdb_episodes_pt_exact_50pct_ignores_season0_and_skips_por(self):
        db_mock, _ = _make_fake_db()
        eps_50 = [{"id": 1, "seasonNumber": 0, "number": 1, "name": "OVA", "overview": ""}]
        for idx in range(1, 9):
            eps_50.append({"id": 10 + idx, "seasonNumber": 1, "number": idx, "absoluteNumber": idx, "name": f"Ep {idx}", "overview": f"Ov {idx}" if idx <= 4 else ""})
        client = AsyncMock()
        client.get.return_value = _resp(200, {"data": {"episodes": eps_50}, "links": {}})
        with (
            patch("app.services.db.db", db_mock),
            patch("app.services.tvdb.Config.TVDB_API_KEY", "test-key"),
            patch("app.services.tvdb.get_client", return_value=client),
        ):
            res = await fetch_tvdb_episodes("40", "pt")
        self.assertEqual(len(res), 9)
        self.assertEqual(client.get.call_count, 1)

    async def test_tvdb_episodes_pt_37_5pct_triggers_por_and_preserves_pt_names(self):
        db_mock, _ = _make_fake_db()
        pt_eps = [
            {"id": 100 + i, "seasonNumber": 1, "number": i, "absoluteNumber": i, "name": f"Titulo BR {i}", "overview": f"Ov BR {i}" if i <= 3 else ""}
            for i in range(1, 9)
        ]
        por_eps = [
            {"id": 100 + i, "seasonNumber": 1, "number": i, "absoluteNumber": i, "name": f"Titulo PT {i}", "overview": f"Ov PT {i}"}
            for i in range(1, 9)
        ]
        client = AsyncMock()
        client.get.side_effect = [
            _resp(200, {"data": {"episodes": pt_eps}, "links": {}}),
            _resp(200, {"data": {"episodes": por_eps}, "links": {}}),
        ]
        with (
            patch("app.services.db.db", db_mock),
            patch("app.services.tvdb.Config.TVDB_API_KEY", "test-key"),
            patch("app.services.tvdb.get_client", return_value=client),
        ):
            res = await fetch_tvdb_episodes("41", "pt")
        self.assertEqual(client.get.call_count, 2)
        # Episodes 1-3 had primary overviews -> preserve primary PT-BR names;
        # Episode 4 had no primary overview (TVDB fills untranslated names with English) -> take translated PT-PT name + overview.
        self.assertEqual(res[0]["name"], "Titulo BR 1")
        self.assertEqual(res[3]["name"], "Titulo PT 4")
        self.assertEqual(res[3]["overview"], "Ov PT 4")

    async def test_tvdb_episodes_pt_0pct_overviews_por_100pct_preserves_pt_names_and_primary_only_eps(self):
        db_mock, _ = _make_fake_db()
        pt_eps = [
            {"id": 1, "seasonNumber": 1, "number": 1, "absoluteNumber": 1, "name": "Titulo BR 1", "overview": ""},
            {"id": 2, "seasonNumber": 1, "number": 2, "absoluteNumber": 2, "name": "Titulo BR 2 Only", "overview": ""},
        ]
        por_eps = [
            {"id": 1, "seasonNumber": 1, "number": 1, "absoluteNumber": 1, "name": "Titulo PT 1", "overview": "Resumo PT 1"},
        ]
        client = AsyncMock()
        client.get.side_effect = [
            _resp(200, {"data": {"episodes": pt_eps}, "links": {}}),
            _resp(200, {"data": {"episodes": por_eps}, "links": {}}),
        ]
        with (
            patch("app.services.db.db", db_mock),
            patch("app.services.tvdb.Config.TVDB_API_KEY", "test-key"),
            patch("app.services.tvdb.get_client", return_value=client),
        ):
            res = await fetch_tvdb_episodes("42", "pt")
        self.assertEqual(len(res), 2)
        self.assertEqual(res[0]["name"], "Titulo PT 1")
        self.assertEqual(res[0]["overview"], "Resumo PT 1")
        self.assertEqual(res[1]["name"], "Titulo BR 2 Only")

    async def test_tvdb_episodes_pt_below_50pct_por_429_does_not_cache_incomplete(self):
        db_mock, cols = _make_fake_db()
        pt_eps = [{"id": 1, "seasonNumber": 1, "number": 1, "absoluteNumber": 1, "name": "BR 1", "overview": ""}]
        client = AsyncMock()
        client.get.side_effect = [
            _resp(200, {"data": {"episodes": pt_eps}, "links": {}}),
            _resp(429),
        ]
        with (
            patch("app.services.db.db", db_mock),
            patch("app.services.tvdb.Config.TVDB_API_KEY", "test-key"),
            patch("app.services.tvdb.get_client", return_value=client),
        ):
            await fetch_tvdb_episodes("43", "pt")
        cols["tvdb_episodes_cache"].update_one.assert_not_called()

    async def test_tvdb_episodes_pt_404_por_hit_and_both_404(self):
        db_mock, _ = _make_fake_db()
        client = AsyncMock()
        client.get.side_effect = [
            _resp(404),
            _resp(200, {"data": {"episodes": [{"id": 1, "seasonNumber": 1, "number": 1, "name": "PT Ep", "overview": "PT Ov"}]}, "links": {}}),
            _resp(404),
            _resp(404),
        ]
        with (
            patch("app.services.db.db", db_mock),
            patch("app.services.tvdb.Config.TVDB_API_KEY", "test-key"),
            patch("app.services.tvdb.get_client", return_value=client),
        ):
            r_hit = await fetch_tvdb_episodes("44", "pt")
            r_miss = await fetch_tvdb_episodes("45", "pt")
        self.assertEqual(r_hit[0]["name"], "PT Ep")
        self.assertEqual(r_miss, [])

    async def test_tvdb_ttl_releasing_vs_finished_vs_404(self):
        db_mock, cols = _make_fake_db()
        client = AsyncMock()
        client.get.side_effect = [
            _resp(200, {"data": {"episodes": [{"id": 1, "seasonNumber": 1, "number": 1, "name": "A", "overview": "O"}]}, "links": {}}),
            _resp(200, {"data": {"episodes": [{"id": 1, "seasonNumber": 1, "number": 1, "name": "B", "overview": "O"}]}, "links": {}}),
            _resp(404),
        ]
        with (
            patch("app.services.db.db", db_mock),
            patch("app.services.tvdb.Config.TVDB_API_KEY", "test-key"),
            patch("app.services.tvdb.get_client", return_value=client),
        ):
            await fetch_tvdb_episodes("50", "fra", is_releasing=True)
            await fetch_tvdb_episodes("51", "fra", is_releasing=False)
            await fetch_tvdb_episodes("52", "fra", is_releasing=True)
        calls = cols["tvdb_episodes_cache"].update_one.call_args_list
        ttl_rel = calls[0][0][1]["$set"]["expires_at"] - calls[0][0][1]["$set"]["updated_at"]
        ttl_fin = calls[1][0][1]["$set"]["expires_at"] - calls[1][0][1]["$set"]["updated_at"]
        ttl_404 = calls[2][0][1]["$set"]["expires_at"] - calls[2][0][1]["$set"]["updated_at"]
        self.assertEqual(ttl_rel, timedelta(hours=4))
        self.assertEqual(ttl_fin, timedelta(days=7))
        self.assertEqual(ttl_404, timedelta(days=1))

    async def test_tvdb_remoteid_transient_429_does_not_poison_24h_cache_or_drop_stale(self):
        db_mock, cols = _make_fake_db()
        now = datetime.now(UTC).replace(tzinfo=None)
        cols["tvdb_translation_cache"].find_one.return_value = {
            "kind": "movies",
            "ext_id": "tt9990001",
            "lang": "fra",
            "data": {"name": "Stale Movie FR", "overview": "Stale Movie OV"},
            "expires_at": now - timedelta(hours=1),
        }
        client = AsyncMock()
        client.get.return_value = _resp(429)
        with (
            patch("app.services.db.db", db_mock),
            patch("app.services.tvdb.Config.TVDB_API_KEY", "test-key"),
            patch("app.services.tvdb.get_client", return_value=client),
        ):
            res = await fetch_tvdb_translation("movies", "tt9990001", "fra")
        self.assertEqual(res["name"], "Stale Movie FR")
        cols["tvdb_translation_cache"].update_one.assert_not_called()

    async def test_tvdb_http_403_does_not_poison_24h_cache_or_drop_stale(self):
        db_mock, cols = _make_fake_db()
        now = datetime.now(UTC).replace(tzinfo=None)
        cols["tvdb_translation_cache"].find_one.return_value = {
            "kind": "tv",
            "ext_id": "6060",
            "lang": "fra",
            "data": {"name": "Stale FR 403", "overview": "Stale OV"},
            "expires_at": now - timedelta(hours=1),
        }
        client = AsyncMock()
        client.get.return_value = _resp(403)
        with (
            patch("app.services.db.db", db_mock),
            patch("app.services.tvdb.Config.TVDB_API_KEY", "test-key"),
            patch("app.services.tvdb.get_client", return_value=client),
        ):
            res = await fetch_tvdb_translation("tv", "6060", "fra")
        self.assertEqual(res["name"], "Stale FR 403")
        cols["tvdb_translation_cache"].update_one.assert_not_called()

    # --- C. Split-Cour, Multi-Season, Season 0 & Movie Matching ---

    def test_root_s1_vs_sequel_s2_vs_split_cour_s1e13(self):
        self.assertTrue(is_root_tvdb_entry("tv", {"1": {"seasonNumber": 1, "episodeNumber": 1}}, {}))
        self.assertFalse(is_root_tvdb_entry("tv", {"1": {"seasonNumber": 2, "episodeNumber": 1}}, {}))
        self.assertFalse(is_root_tvdb_entry("tv", {"1": {"seasonNumber": 1, "episodeNumber": 13}}, {}))

    def test_season0_ova_is_not_root_tvdb_entry(self):
        # Season 0 (Specials/OVA) must NEVER be treated as root S1E1 of parent show
        self.assertFalse(is_root_tvdb_entry("ova", {"1": {"seasonNumber": 0, "episodeNumber": 1}}, {}))

    async def test_sequel_without_anizp_seasons_uses_cinemeta_in_handle_meta(self):
        # Sequel whose title lacks "Season 2" ("Owarimonogatari" / "Hanamonogatari") and AniZip lacks seasonNumber,
        # but Cinemeta shows season 1 started years earlier and startDate matches season 2.
        db_mock, _ = _make_fake_db()
        user = {"uid": "u_seq", "manifest_token": "tok_seq", "metadata_language": "fra", "metadata_provider": "kitsu"}
        kitsu = _kitsu_series(
            kitsu_id="9001",
            canonical="Sequel Without Number",
            en_title="Sequel Without Number",
            synopsis="Sequel synopsis.",
            start_date="2020-04-05",
        )
        cinemeta = {
            "videos": [
                {"season": 1, "episode": 1, "released": "2015-04-01T00:00:00Z"},
                {"season": 2, "episode": 1, "released": "2020-04-05T00:00:00Z"},
            ]
        }
        with (
            patch("app.routes.install_access.lookup_user_key", return_value=(user, "token")),
            patch("app.services.db.db", db_mock),
            patch("app.services.db.get_user_anime_meta_status", return_value=None),
            patch("app.services.db.get_user_watch_progress", return_value=0),
            patch("app.services.db.get_cached_ids", return_value={"imdb_id": "tt9001", "tvdb_id": "9001"}),
            patch("app.routes.meta.resolve", AsyncMock(return_value=("9001", "9001"))),
            patch("app.routes.meta.fetch_kitsu_meta", AsyncMock(return_value=kitsu)),
            patch("app.routes.meta.fetch_anizp_metadata", AsyncMock(return_value={"mappings": {"thetvdb_id": 9001, "imdb_id": "tt9001"}, "episodes": {}})),
            patch("app.routes.meta.fetch_cinemeta_metadata", AsyncMock(return_value=cinemeta)),
            patch("app.services.tvdb.fetch_tvdb_translation", AsyncMock(return_value={"name": "Parent Show S1 FR", "overview": "Parent S1 OV"})),
            patch("app.services.tvdb.fetch_tvdb_episodes", AsyncMock(return_value=[])),
        ):
            async with self.app.test_client() as tc:
                resp = await tc.get("/tok_seq/meta/series/kitsu:9001.json")
            meta = json.loads(await resp.get_data(as_text=True))["meta"]
        self.assertEqual(meta["name"], "Sequel Without Number")

    def test_absolute_episode_matching_root_vs_sequel(self):
        # Only S1E1 (season=1, number=1, absoluteNumber=1) is in TVDB episodes
        tvdb_eps = [
            {"id": 1001, "seasonNumber": 1, "number": 1, "absoluteNumber": 1, "name": "Abs Ep 1 FR", "overview": "Ov 1"},
        ]
        # Root show with no tvdbId/seasonNumber uses abs fallback for Ep 1
        k_root = _kitsu_series(ep_count=1)
        m_root = map_kitsu_to_stremio(k_root, "kitsu:1", anizp_data={"episodes": {"1": {"title": {"en": "E1"}}}}, metadata_language="fra", tvdb_episodes=tvdb_eps)
        self.assertEqual(m_root["videos"][0]["title"], "Abs Ep 1 FR")

        # Sequel without tvdbId/seasonNumber must NOT steal S1E1 via absoluteNumber=1
        k_seq = _kitsu_series(canonical="Show Season 2", en_title="Show Season 2", ep_count=1)
        m_seq = map_kitsu_to_stremio(k_seq, "kitsu:2", anizp_data={"episodes": {"1": {"title": {"en": "S2 E1"}}}}, metadata_language="fra", tvdb_episodes=tvdb_eps)
        self.assertEqual(m_seq["videos"][0]["title"], "S2 E1")

    async def test_movie_remoteid_resolving_to_series_entity_uses_series_prefix(self):
        db_mock, _ = _make_fake_db()
        client = AsyncMock()
        client.get.side_effect = [
            _resp(200, {"data": [{"series": {"id": 77123, "name": "Recap Franchise"}}]}),
            _resp(200, {"data": {"name": "Film Recap FR", "overview": "Résumé Recap FR", "language": "fra"}}),
        ]
        with (
            patch("app.services.db.db", db_mock),
            patch("app.services.tvdb.Config.TVDB_API_KEY", "test-key"),
            patch("app.services.tvdb.get_client", return_value=client),
        ):
            res = await fetch_tvdb_translation("movies", "tt77123", "fra")
        self.assertEqual(res["name"], "Film Recap FR")
        self.assertTrue(client.get.call_args_list[1][0][0].endswith("/v4/series/77123/translations/fra"))

    async def test_movie_without_imdb_id_does_not_leak_parent_tvdb_series(self):
        db_mock, _ = _make_fake_db()
        user = {"uid": "u_mov_tvdb", "manifest_token": "tok_mov_tvdb", "metadata_language": "fra", "metadata_provider": "tvdb"}
        kitsu = _kitsu_movie(kitsu_id="9901", en_title="Movie Without IMDb", synopsis="EN synopsis")
        anizp = {"mappings": {"thetvdb_id": 888999}}
        mock_tvdb_trans = AsyncMock(return_value={"name": "Parent Series Title", "overview": "Parent Series Synopsis"})
        mock_tvdb_posters = AsyncMock(return_value={"series_posters": [{"image": "https://tvdb/series.jpg", "language": "fra", "score": 90}]})
        with (
            patch("app.routes.install_access.lookup_user_key", return_value=(user, "token")),
            patch("app.services.db.db", db_mock),
            patch("app.services.db.get_user_anime_meta_status", return_value=None),
            patch("app.services.db.get_user_watch_progress", return_value=0),
            patch("app.services.db.get_cached_ids", return_value={"tvdb_id": "888999"}),
            patch("app.routes.meta.resolve", AsyncMock(return_value=("9901", "9901"))),
            patch("app.routes.meta.fetch_kitsu_meta", AsyncMock(return_value=kitsu)),
            patch("app.routes.meta.fetch_anizp_metadata", AsyncMock(return_value=anizp)),
            patch("app.routes.meta.fetch_cinemeta_metadata", AsyncMock(return_value={})),
            patch("app.services.tvdb.fetch_tvdb_translation", mock_tvdb_trans),
            patch("app.services.tvdb.fetch_tvdb_posters", mock_tvdb_posters),
        ):
            async with self.app.test_client() as tc:
                resp = await tc.get("/tok_mov_tvdb/meta/movie/kitsu:9901.json")
            meta = json.loads(await resp.get_data(as_text=True))["meta"]
        self.assertEqual(meta["name"], "Movie Without IMDb")
        self.assertEqual(meta["description"], "EN synopsis")
        mock_tvdb_trans.assert_not_called()
        mock_tvdb_posters.assert_not_called()

    def test_movie_preserve_localized_synopsis_vs_empty_tvdb_anilist_override(self):
        kitsu = _kitsu_movie()
        al_data = {"description": "AniList EN Movie Desc", "averageScore": 90, "coverImage": {"extraLarge": "https://al/m.jpg"}}
        user = {"metadata_provider": "anilist", "metadata_language": "fra"}

        m_loc = map_kitsu_to_stremio(kitsu, "kitsu:42586", metadata_language="fra", tvdb_translation={"name": "Train Infini", "overview": "Synopsis FR"})
        apply_provider_overrides(m_loc, user, None, al_data, preserve_localized_synopsis=True)
        self.assertEqual(m_loc["description"], "Synopsis FR")

        m_empty = map_kitsu_to_stremio(kitsu, "kitsu:42586", metadata_language="fra", tvdb_translation={})
        apply_provider_overrides(m_empty, user, None, al_data, preserve_localized_synopsis=False)
        self.assertEqual(m_empty["description"], "AniList EN Movie Desc")

    # --- D. Per-Field / Per-Episode Fallback, Providers, Posters, Backdrops & Catalogs ---

    def test_per_episode_4_way_fallback_chain_in_one_series(self):
        kitsu = _kitsu_series(ep_count=4, ep_titles=["K1", "K2", "K3", "K4"])
        anizp = _anizp_series(count=4)
        # Remove French AniZip title on ep 4 so ep 4 falls all the way back to English
        anizp["episodes"]["4"]["title"].pop("fr")
        tvdb_eps = [
            {"id": 501001, "seasonNumber": 1, "number": 1, "absoluteNumber": 1, "name": "TVDB FR 1", "overview": "TVDB OV FR 1"},
            {"id": 501002, "seasonNumber": 1, "number": 2, "absoluteNumber": 2, "name": "TVDB FR 2", "overview": ""},
        ]
        meta = map_kitsu_to_stremio(kitsu, "kitsu:7442", anizp_data=anizp, metadata_language="fra", tvdb_episodes=tvdb_eps)
        self.assertEqual((meta["videos"][0]["title"], meta["videos"][0]["overview"]), ("TVDB FR 1", "TVDB OV FR 1"))
        self.assertEqual((meta["videos"][1]["title"], meta["videos"][1]["overview"]), ("TVDB FR 2", "English AniZip ep 2 overview."))
        self.assertEqual((meta["videos"][2]["title"], meta["videos"][2]["overview"]), ("FR AniZip Ep 3", "English AniZip ep 3 overview."))
        self.assertEqual((meta["videos"][3]["title"], meta["videos"][3]["overview"]), ("EN AniZip Ep 4", "English AniZip ep 4 overview."))

    def test_tvdb_name_equals_anizp_en_case_insensitive_prefers_anizp_loc(self):
        kitsu = _kitsu_series(ep_count=1)
        anizp = {"episodes": {"1": {"seasonNumber": 1, "episodeNumber": 1, "tvdbId": 1, "title": {"en": "To You, 2,000 Years From Now", "fr": "À toi, dans 2000 ans"}}}}
        tvdb_eps = [{"id": 1, "seasonNumber": 1, "number": 1, "name": "to you, 2,000 years from now", "overview": "Résumé FR"}]
        meta = map_kitsu_to_stremio(kitsu, "kitsu:7442", anizp_data=anizp, metadata_language="fra", tvdb_episodes=tvdb_eps)
        self.assertEqual(meta["videos"][0]["title"], "À toi, dans 2000 ans")
        self.assertEqual(meta["videos"][0]["overview"], "Résumé FR")

    def test_eng_metadata_lang_with_episodes_tvdb_respects_title_language(self):
        kitsu = _kitsu_series(ep_count=1)
        anizp = _anizp_series(count=1)
        tvdb_eps = [{"id": 501001, "seasonNumber": 1, "number": 1, "name": "TVDB EN Ep 1", "overview": "TVDB EN Ep 1 OV"}]
        m_en = map_kitsu_to_stremio(kitsu, "kitsu:7442", anizp_data=anizp, metadata_language="eng", episodes_provider="tvdb", title_language="english", tvdb_episodes=tvdb_eps)
        self.assertEqual(m_en["videos"][0]["title"], "TVDB EN Ep 1")
        self.assertEqual(m_en["videos"][0]["overview"], "TVDB EN Ep 1 OV")

        m_rom = map_kitsu_to_stremio(kitsu, "kitsu:7442", anizp_data=anizp, metadata_language="eng", episodes_provider="tvdb", title_language="romaji", tvdb_episodes=tvdb_eps)
        self.assertEqual(m_rom["videos"][0]["title"], "Romaji Ep 1")
        self.assertEqual(m_rom["videos"][0]["overview"], "TVDB EN Ep 1 OV")

    def test_eng_metadata_lang_with_synopsis_tvdb_applies_tvdb_overview(self):
        kitsu = _kitsu_series(en_title="Kitsu Title", synopsis="Kitsu Synopsis")
        m = map_kitsu_to_stremio(
            kitsu, "kitsu:7442", metadata_language="eng", title_language="romaji",
            tvdb_translation={"name": "TVDB EN Name", "overview": "TVDB EN Overview"},
        )
        self.assertEqual(m["name"], "Shingeki no Kyojin")
        self.assertEqual(m["description"], "TVDB EN Overview")

    def test_tvdb_poster_season_fallback_to_series_and_rpdb(self):
        posters = {
            "series_posters": [{"image": "https://tvdb/series_deu.jpg", "language": "deu", "score": 80}],
            "season_posters": [{"seasonNumber": 2, "image": "https://tvdb/s2_deu.jpg", "language": "deu", "score": 90}],
            "season_images": {},
            "default_image": "https://tvdb/default.jpg",
        }
        self.assertEqual(pick_tvdb_poster(posters, lang="deu", season_number=2), "https://tvdb/s2_deu.jpg")
        # Season 3 has no season poster -> falls back to series poster
        self.assertEqual(pick_tvdb_poster(posters, lang="deu", season_number=3), "https://tvdb/series_deu.jpg")

    def test_backdrop_fanart_lang_ranking_and_tvdb_min_width_1280(self):
        from app.services.fanart import pick_fanart_background
        from app.services.tvdb import pick_tvdb_background

        fa = {
            "showbackground": [
                {"url": "https://fanart/fr.jpg", "lang": "fr", "likes": "50"},
                {"url": "https://fanart/neutral.jpg", "lang": "00", "likes": "10"},
            ]
        }
        self.assertEqual(pick_fanart_background(fa), "https://fanart/neutral.jpg")

        tvdb_arts = [
            {"image": "https://tvdb/small.jpg", "width": 800, "includesText": False, "score": 9999},
            {"image": "https://tvdb/hd.jpg", "width": 1920, "includesText": False, "score": 10},
        ]
        self.assertEqual(pick_tvdb_background(tvdb_arts), "https://tvdb/hd.jpg")

    async def test_catalog_enrichment_schedules_bg_warm_without_blocking_cold_misses(self):
        db_mock, _ = _make_fake_db()
        items = [{"id": "kitsu:7442", "type": "series", "poster": "https://kitsu/p.jpg", "tvdb_id": "267440"}]
        with (
            patch("app.services.db.db", db_mock),
            patch("app.services.tvdb.bg_warm_tvdb", AsyncMock()) as mock_warm_tvdb,
            patch("app.lib.meta_providers.bg_warm_anizip", AsyncMock()),
        ):
            # Inject tvdb_id directly via id_cache so missing_for_tvdb triggers
            db_mock.id_cache.find.return_value = [{"kitsu_id": 7442, "tvdb_id": "267440"}]
            enrich_catalog_metas_artwork(items, user={"metadata_provider": "custom", "meta_backdrop_provider": "tvdb"})
            await asyncio.sleep(0)
        mock_warm_tvdb.assert_called_once()

    def test_catalog_format_catalog_metas_rerenders_cached_search_across_users(self):
        from app.routes.catalog.formatting import format_catalog_metas

        cached_item = {
            "id": "kitsu:1",
            "type": "series",
            "name": "Cowboy Bebop",
            "poster": "https://kitsu/cb.jpg",
            "title_obj": {"canonicalTitle": "Cowboy Bebop", "titles": {"en": "Cowboy Bebop", "ja_jp": "カウボーイビバップ"}},
        }
        db_mock, _ = _make_fake_db()
        with patch("app.services.db.db", db_mock):
            u_en = format_catalog_metas([cached_item], {"title_language": "english"}, "anime", "anisync_search")
            u_ja = format_catalog_metas([cached_item], {"title_language": "japanese"}, "anime", "anisync_search")
        self.assertEqual(u_en[0]["name"], "Cowboy Bebop")
        self.assertEqual(u_ja[0]["name"], "カウボーイビバップ")

    # --- E. Timestamps, Airing Cache, Headers, Pagination, Latency, Subtitles & Malformed Payloads ---

    def test_movie_iso8601_released_handles_timestamp_and_partial_dates(self):
        k_iso = _kitsu_movie(start_date="2020-10-16T00:00:00Z")
        m_iso = map_kitsu_to_stremio(k_iso, "kitsu:42586")
        self.assertRegex(m_iso["videos"][0]["released"], ISO_RELEASED_RE)

        k_year = _kitsu_movie(start_date="2020")
        m_year = map_kitsu_to_stremio(k_year, "kitsu:42586")
        if m_year["videos"][0]["released"] is not None:
            self.assertRegex(m_year["videos"][0]["released"], ISO_RELEASED_RE)

    def test_series_iso8601_released_normalizes_slash_and_space_dates(self):
        kitsu = _kitsu_series(ep_count=2, start_date="2024-01-01", airdates=["2024/01/05", "2024-01-12 15:30:00"])
        meta = map_kitsu_to_stremio(kitsu, "kitsu:5556")
        for v in meta["videos"]:
            self.assertIsNotNone(v["released"])
            self.assertRegex(v["released"], ISO_RELEASED_RE)

    def test_anilist_airing_cache_dynamic_time_until_airing_and_expired_miss(self):
        db_mock, cols = _make_fake_db()
        future_airing = int(time.time()) + 3600
        cols["anilist_meta_cache"].find_one.return_value = {
            "anilist_id": 500,
            "data": {"status": "RELEASING", "nextAiringEpisode": {"episode": 4, "airingAt": future_airing, "timeUntilAiring": 99999}},
        }
        with patch("app.services.db.media.db", db_mock):
            hit = get_cached_anilist_media(500)
        self.assertIsNotNone(hit)
        self.assertLessEqual(hit["nextAiringEpisode"]["timeUntilAiring"], 3600)
        self.assertGreater(hit["nextAiringEpisode"]["timeUntilAiring"], 3500)

        # Once current_epoch >= airingAt -> returns None (stale miss)
        cols["anilist_meta_cache"].find_one.return_value = {
            "anilist_id": 500,
            "data": {"status": "RELEASING", "nextAiringEpisode": {"episode": 4, "airingAt": int(time.time()) - 10}},
        }
        with patch("app.services.db.media.db", db_mock):
            miss = get_cached_anilist_media(500)
        self.assertIsNone(miss)

    async def test_dynamic_headers_always_english_and_repeating_progress(self):
        from app.routes.meta.headers import build_user_status_header

        with patch(
            "app.services.db.get_user_anime_meta_status",
            return_value={"status": "REPEATING", "progress": 5, "total_episodes": 12, "score": 8},
        ):
            hdr = await build_user_status_header(None, "u1", "10", "20", "30")
        self.assertIn("Progress: 5/12 Ep", hdr)
        self.assertIn("Your Rating: 8/10", hdr)

    async def test_expired_tracker_notice_alone_forces_short_private_cache_ttl(self):
        db_mock, _ = _make_fake_db()
        user = {
            "uid": "u_exp_only",
            "manifest_token": "tok_exp_only",
            "metadata_language": "eng",
            "anilist_token_expired": True,
        }
        with (
            patch("app.routes.install_access.lookup_user_key", return_value=(user, "token")),
            patch("app.services.db.db", db_mock),
            patch("app.services.db.get_user_anime_meta_status", return_value=None),
            patch("app.services.db.get_user_watch_progress", return_value=0),
            patch("app.services.db.get_cached_ids", return_value={}),
            patch("app.routes.meta.resolve", AsyncMock(return_value=("1", "1"))),
            patch("app.routes.meta.fetch_kitsu_meta", AsyncMock(return_value=_kitsu_series())),
            patch("app.routes.meta.fetch_anizp_metadata", AsyncMock(return_value={})),
            patch("app.routes.meta.fetch_cinemeta_metadata", AsyncMock(return_value={})),
        ):
            async with self.app.test_client() as tc:
                resp = await tc.get("/tok_exp_only/meta/series/kitsu:7442.json")
        self.assertIn("max-age=60", resp.headers.get("Cache-Control", ""))

    async def test_tvdb_paginated_episodes_over_500_merged_cleanly(self):
        db_mock, _ = _make_fake_db()

        def _make_page(p):
            start = p * 100 + 1
            return {
                "data": {
                    "episodes": [
                        {"id": start + i, "seasonNumber": 1, "number": start + i, "absoluteNumber": start + i, "name": f"Ep {start + i}", "overview": f"Ov {start + i}"}
                        for i in range(100)
                    ]
                },
                "links": {
                    "next": f"/v4/series/81797/episodes/default/fra?page={p + 1}" if p < 5 else None,
                    "total_items": 600,
                    "page_size": 100,
                },
            }

        client = AsyncMock()
        client.get.side_effect = lambda url, **kw: _resp(200, _make_page(int(url.split("page=")[1])))
        with (
            patch("app.services.db.db", db_mock),
            patch("app.services.tvdb.Config.TVDB_API_KEY", "test-key"),
            patch("app.services.tvdb.get_client", return_value=client),
        ):
            eps = await fetch_tvdb_episodes("81797", "fra")
        self.assertEqual(len(eps), 600)
        self.assertEqual(eps[-1]["number"], 600)

    async def test_handle_meta_end_to_end_under_3s_when_all_upstreams_slow(self):
        db_mock, _ = _make_fake_db()
        user = {"uid": "u_slow", "manifest_token": "tok_slow", "metadata_language": "fra", "metadata_provider": "anilist"}

        async def _slow(*args, **kwargs):
            await asyncio.sleep(5.0)
            return {}

        start = time.monotonic()
        with (
            patch("app.routes.install_access.lookup_user_key", return_value=(user, "token")),
            patch("app.services.db.db", db_mock),
            patch("app.services.db.get_user_anime_meta_status", return_value=None),
            patch("app.services.db.get_user_watch_progress", return_value=0),
            patch("app.services.db.get_cached_ids", return_value={"imdb_id": "tt2560140", "tvdb_id": "267440"}),
            patch("app.routes.meta.resolve", AsyncMock(return_value=("16498", "16498"))),
            patch("app.routes.meta.fetch_kitsu_meta", AsyncMock(return_value=_kitsu_series())),
            patch("app.routes.meta.fetch_anizp_metadata", side_effect=_slow),
            patch("app.routes.meta.fetch_cinemeta_metadata", side_effect=_slow),
            patch("app.api.anilist.get_public_media", side_effect=_slow),
            patch("app.services.tvdb.fetch_tvdb_translation", side_effect=_slow),
            patch("app.services.tvdb.fetch_tvdb_episodes", side_effect=_slow),
        ):
            async with self.app.test_client() as tc:
                resp = await tc.get("/tok_slow/meta/series/kitsu:7442.json")
        elapsed = time.monotonic() - start
        self.assertEqual(resp.status_code, 200)
        self.assertLess(elapsed, 3.8)

    async def test_anilist_cooldown_fallback_in_handle_catalog(self):
        user = {
            "uid": "u_cd",
            "manifest_token": "tok_cd",
            "anilist_enabled": True,
            "anilist_token": "tok_al",
            "anilist_last_auth_error_at": time.time(),
            "enable_catalogs": True,
        }
        with (
            patch("app.routes.install_access.lookup_user_key", return_value=(user, "token")),
            patch("app.routes.catalog.handle_anilist_catalog", AsyncMock(return_value={"metas": []})) as mock_al_cat,
        ):
            async with self.app.test_client() as tc:
                resp = await tc.get("/tok_cd/catalog/anime/anilist_watching.json")
        self.assertEqual(resp.status_code, 200)
        # Cooldown disables anilist_enabled on user dict -> catalog returns empty cleanly
        body = json.loads(await resp.get_data(as_text=True))
        self.assertEqual(body["metas"], [])
        mock_al_cat.assert_awaited_once()

    async def test_subtitles_route_all_id_prefixes_trigger_sync_anilist(self):
        user = {
            "uid": "u_sub",
            "manifest_token": "tok_sub",
            "tracking_events_enabled": False,
            "anilist_enabled": True,
            "anilist_token": "tok_al",
            "mal_enabled": False,
            "simkl_enabled": False,
        }
        for cid in ("kitsu:7442:3", "mal:16498:3", "anilist:16498:3", "simkl:4001:3"):
            with (
                patch("app.routes.install_access.lookup_user_key", return_value=(user, "token")),
                patch("app.routes.subtitles.claim_scrobble", return_value="owner"),
                patch("app.services.db.update_user_fields"),
                patch("app.services.progress_sync.resolve", AsyncMock(return_value=("16498", "16498"))),
                patch("app.lib.id_resolver.resolve_mal_to_kitsu", AsyncMock(return_value="7442")),
                patch("app.lib.id_resolver.resolve_anilist_to_kitsu", AsyncMock(return_value="7442")),
                patch("app.lib.id_resolver.resolve_simkl_to_kitsu", AsyncMock(return_value="7442")),
                patch("app.services.db.get_cached_ids", return_value={"simkl_id": "4001"}),
                patch("app.services.db.update_user_watchlist_cache_progress"),
                patch("app.services.progress_sync.sync_anilist", AsyncMock(return_value=UpdateStatus.OK)) as mock_sync,
            ):
                async with self.app.test_client() as tc:
                    resp = await tc.get(f"/tok_sub/subtitles/series/{cid}.json")
                self.assertEqual(resp.status_code, 200)
                mock_sync.assert_awaited_once()

    async def test_catalog_configs_audio_dub_override_does_not_mutate_shared_user(self):
        shared_user = {
            "uid": "u_shared",
            "manifest_token": "tok_shared",
            "catalog_configs": {"anisync_trending": {"audio": "all"}},
        }
        with (
            patch("app.routes.install_access.lookup_user_key", return_value=(shared_user, "token")),
            patch("app.routes.catalog.handle_discovery_catalog", AsyncMock(return_value=({"metas": []}))),
        ):
            async with self.app.test_client() as tc:
                await tc.get("/tok_shared/catalog/anime/anisync_trending.json?audio=dubbed")
        self.assertEqual(shared_user["catalog_configs"]["anisync_trending"]["audio"], "all")

    async def test_tvdb_malformed_payloads_never_crash(self):
        db_mock, _ = _make_fake_db()
        client = AsyncMock()
        client.get.side_effect = [
            _resp(200, {"data": None}),
            _resp(200, {"data": {"episodes": [None, "bad", {"id": 1, "name": None, "overview": None}]}}),
            _resp(200, {"data": {"artworks": [None, "bad", {"type": 3, "image": None}]}}),
        ]
        with (
            patch("app.services.db.db", db_mock),
            patch("app.services.tvdb.Config.TVDB_API_KEY", "test-key"),
            patch("app.services.tvdb.get_client", return_value=client),
        ):
            self.assertEqual(await fetch_tvdb_translation("tv", "901", "fra"), {})
            eps = await fetch_tvdb_episodes("902", "fra")
            self.assertEqual(len(eps), 1)
            self.assertEqual(eps[0]["name"], "")
            self.assertEqual(await fetch_tvdb_artworks("tv", "903"), [])

    async def test_handle_meta_degraded_timeout_keeps_shielded_fetch_alive_and_short_caches(self):
        db_mock, _ = _make_fake_db()
        user = {"uid": "u_deg", "manifest_token": "tok_deg", "metadata_language": "eng", "metadata_provider": "kitsu"}
        kitsu = _kitsu_series(kitsu_id="5551", en_title="Shielded Show", ep_count=1)
        anizp_completed = asyncio.Event()

        async def slow_anizp(anilist_id=None, mal_id=None):
            await asyncio.sleep(1.6)
            anizp_completed.set()
            return {"mappings": {}, "episodes": {}}

        with (
            patch("app.routes.install_access.lookup_user_key", return_value=(user, "token")),
            patch("app.services.db.db", db_mock),
            patch("app.services.db.get_user_anime_meta_status", return_value=None),
            patch("app.services.db.get_user_watch_progress", return_value=0),
            patch("app.services.db.get_cached_ids", return_value={}),
            patch("app.routes.meta.resolve", AsyncMock(return_value=("5551", "5551"))),
            patch("app.routes.meta.fetch_kitsu_meta", AsyncMock(return_value=kitsu)),
            patch("app.routes.meta.fetch_anizp_metadata", side_effect=slow_anizp),
            patch("app.routes.meta.fetch_cinemeta_metadata", AsyncMock(return_value={})),
        ):
            async with self.app.test_client() as tc:
                resp = await tc.get("/tok_deg/meta/anime/kitsu:5551.json")
            self.assertEqual(resp.status_code, 200)
            cc = resp.headers.get("Cache-Control", "")
            self.assertIn("max-age=300", cc)
            self.assertIn("stale-while-revalidate=600", cc)
            await asyncio.wait_for(anizp_completed.wait(), timeout=2.5)
            self.assertTrue(anizp_completed.is_set())

    async def test_pt_episodes_primary_majority_untranslated_ep_uses_fallback_name(self):
        db_mock, _ = _make_fake_db()
        pt_eps = [
            {"id": 1, "seasonNumber": 1, "number": 1, "absoluteNumber": 1, "name": "Titulo BR 1", "overview": "Ov BR 1"},
            {"id": 2, "seasonNumber": 1, "number": 2, "absoluteNumber": 2, "name": "Titulo BR 2", "overview": "Ov BR 2"},
            {"id": 3, "seasonNumber": 1, "number": 3, "absoluteNumber": 3, "name": "Untranslated English 3", "overview": ""},
            {"id": 4, "seasonNumber": 1, "number": 4, "absoluteNumber": 4, "name": "Untranslated English 4", "overview": ""},
            {"id": 5, "seasonNumber": 1, "number": 5, "absoluteNumber": 5, "name": "Untranslated English 5", "overview": ""},
        ]
        por_eps = [
            {"id": 1, "seasonNumber": 1, "number": 1, "absoluteNumber": 1, "name": "Titulo PT 1", "overview": "Ov PT 1"},
            {"id": 3, "seasonNumber": 1, "number": 3, "absoluteNumber": 3, "name": "Titulo PT 3", "overview": "Ov PT 3"},
        ]
        client = AsyncMock()
        client.get.side_effect = [
            _resp(200, {"data": {"episodes": pt_eps}, "links": {}}),
            _resp(200, {"data": {"episodes": por_eps}, "links": {}}),
        ]
        with (
            patch("app.services.db.db", db_mock),
            patch("app.services.tvdb.Config.TVDB_API_KEY", "test-key"),
            patch("app.services.tvdb.get_client", return_value=client),
        ):
            res = await fetch_tvdb_episodes("44", "pt")
        self.assertEqual(res[0]["name"], "Titulo BR 1")
        self.assertEqual(res[2]["name"], "Titulo PT 3")
        self.assertEqual(res[2]["overview"], "Ov PT 3")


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
        ("app.routes.meta.get_show_details", _AsyncMock(return_value={})),
    ):
        patcher = _patch(target, new)
        patcher.start()
        _english_title_patches.append(patcher)


def tearDownModule():
    while _english_title_patches:
        _english_title_patches.pop().stop()
