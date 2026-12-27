import tests  # noqa: F401  isort: skip

import unittest
from unittest.mock import AsyncMock, patch

from tests.phase6a_test_support import isolated_configure_save

from app.lib.languages import (
    SUPPORTED_METADATA_LANGUAGES,
    get_anizp_language_key,
    get_tvdb_language_codes,
    normalize_metadata_language,
)
from app.routes.meta.stremio import _resolve_localized_episode_text
from app.routes.ui.config_form import handle_configure_form
from run import app


class TestMetadataLanguagesRusKorZho(unittest.IsolatedAsyncioTestCase):

    def test_normalization_new_languages_and_aliases(self):
        """Test normalization for rus, kor, zho and their aliases, including mixed case."""
        # Russian
        for val in ["ru", "rus", "russian", "русский", "RU", "Rus", "Russian", "РУССКИЙ"]:
            self.assertEqual(normalize_metadata_language(val), "rus", f"Failed for {val}")

        # Korean
        for val in ["ko", "kr", "kor", "korean", "한국어", "KO", "KR", "Kor", "Korean"]:
            self.assertEqual(normalize_metadata_language(val), "kor", f"Failed for {val}")

        # Chinese (Simplified)
        for val in [
            "zh", "zho", "chi", "zh-cn", "zh_cn", "zh-hans", "zh_hans",
            "chinese", "中文", "简体中文", "ZH", "Zho", "CHI", "Zh-Hans", "ZH_HANS", "Chinese"
        ]:
            self.assertEqual(normalize_metadata_language(val), "zho", f"Failed for {val}")

    def test_unsupported_languages_fallback_to_eng(self):
        """Ensure Traditional Chinese and other unadded languages fall back to eng."""
        for val in ["zh-tw", "zh_tw", "zh-hant", "zh_hant", "zhtw", "ara", "arabic", "pol", "hin", "unknown"]:
            self.assertEqual(normalize_metadata_language(val), "eng", f"Should fallback to eng for {val}")

    def test_existing_languages_unbroken(self):
        """Ensure all 8 pre-existing languages and standard aliases remain intact."""
        existing_langs = ["eng", "fra", "spa", "deu", "ita", "pt", "por", "jpn"]
        for code in existing_langs:
            self.assertIn(code, SUPPORTED_METADATA_LANGUAGES)
            self.assertEqual(normalize_metadata_language(code), code)

        self.assertEqual(normalize_metadata_language("en"), "eng")
        self.assertEqual(normalize_metadata_language("french"), "fra")
        self.assertEqual(normalize_metadata_language("es"), "spa")
        self.assertEqual(normalize_metadata_language("de"), "deu")
        self.assertEqual(normalize_metadata_language("it"), "ita")
        self.assertEqual(normalize_metadata_language("pt-br"), "pt")
        self.assertEqual(normalize_metadata_language("pt-pt"), "por")
        self.assertEqual(normalize_metadata_language("ja"), "jpn")

    def test_get_tvdb_language_codes(self):
        """Verify TVDB language codes and fallbacks."""
        self.assertEqual(get_tvdb_language_codes("rus"), ("rus", None))
        self.assertEqual(get_tvdb_language_codes("kor"), ("kor", None))
        self.assertEqual(get_tvdb_language_codes("zho"), ("zho", None))

    def test_get_anizp_language_key(self):
        """Verify AniZip language keys."""
        self.assertEqual(get_anizp_language_key("rus"), "ru")
        self.assertEqual(get_anizp_language_key("kor"), "ko")
        self.assertEqual(get_anizp_language_key("zho"), "zh-Hans")

    async def test_settings_save_config_form(self):
        """Verify settings form stores normalized values for new languages and falls back for unaliased."""
        user = {"uid": "u_test_langs", "manifest_token": "tok_test_langs"}

        with isolated_configure_save(user):
            await handle_configure_form(user, {"metadata_language": "ru"})
            self.assertEqual(user.get("metadata_language"), "rus")

            await handle_configure_form(user, {"metadata_language": "zh-hans"})
            self.assertEqual(user.get("metadata_language"), "zho")

            await handle_configure_form(user, {"metadata_language": "zh-tw"})
            self.assertEqual(user.get("metadata_language"), "eng")

    async def test_configure_page_rendering(self):
        """Verify configure template renders a native select with Korean selected and all languages available."""
        user = {
            "uid": "u_render_test",
            "username": "LangTester",
            "manifest_token": "tok_render_langs",
            "metadata_language": "kor",
            "catalogs": [],
        }

        with patch("app.routes.ui.routes.get_user", return_value=user), patch("app.routes.ui.routes.can_edit_settings", return_value=True), \
             patch("app.routes.ui.routes.get_user_by_manifest_token", return_value=user):
            async with app.test_client() as tc:
                resp = await tc.get("/tok_render_langs/configure")
                self.assertEqual(resp.status_code, 200)
                html = await resp.get_data(as_text=True)

                # Selected language
                self.assertIn('id="metadata_language"', html)
                self.assertIn('value="kor" selected', html)
                self.assertIn("Korean (한국어)", html)

                # Confirm all 11 languages are present in the dropdown
                expected_labels = [
                    "English", "French (Français)", "Spanish (Español)", "German (Deutsch)",
                    "Italian (Italiano)", "Portuguese - Brazil (Português BR)",
                    "Portuguese - Portugal (Português)", "Russian (Русский)",
                    "Korean (한국어)", "Chinese - Simplified (简体中文)", "Japanese (日本語)"
                ]
                for label in expected_labels:
                    self.assertIn(label, html)

    def test_resolve_localized_episode_text(self):
        """Test episode resolution with Cyrillic, Hangul, and CJK text."""
        # 1. Russian translated name wins
        tvdb_ep_rus = {"name": "Сборище блюзов", "overview": "Описание эпизода"}
        anizp_ep = {"title": {"en": "Asteroid Blues", "ru": "Астероидный блюз"}}
        title, ov = _resolve_localized_episode_text(
            norm_lang="rus",
            anizp_code="ru",
            base_ep_title="Episode 1",
            base_overview="English overview",
            anizp_ep=anizp_ep,
            tvdb_ep=tvdb_ep_rus,
            episodes_provider="anizp",
            title_language="english",
        )
        self.assertEqual(title, "Сборище блюзов")
        self.assertEqual(ov, "Описание эпизода")

        # 2. TVDB matches English name -> falls back to AniZip localized title
        tvdb_ep_untranslated = {"name": "Asteroid Blues", "overview": ""}
        title, ov = _resolve_localized_episode_text(
            norm_lang="kor",
            anizp_code="ko",
            base_ep_title="Episode 1",
            base_overview="English overview",
            anizp_ep={"title": {"en": "Asteroid Blues", "ko": "소행성 블루스"}},
            tvdb_ep=tvdb_ep_untranslated,
            episodes_provider="anizp",
            title_language="english",
        )
        self.assertEqual(title, "소행성 블루스")
        self.assertEqual(ov, "English overview")

        # 3. Empty TVDB overview keeps base overview
        tvdb_ep_zho = {"name": "第1集", "overview": ""}
        title, ov = _resolve_localized_episode_text(
            norm_lang="zho",
            anizp_code="zh-Hans",
            base_ep_title="Episode 1",
            base_overview="English overview",
            anizp_ep={},
            tvdb_ep=tvdb_ep_zho,
            episodes_provider="anizp",
            title_language="english",
        )
        self.assertEqual(title, "第1集")
        self.assertEqual(ov, "English overview")

    async def test_handle_meta_rus_and_zho_fallback(self):
        """Verify handle_meta with Russian translation and Chinese fallback to English."""
        from app.routes.meta import handle_meta

        kitsu_mock = {
            "data": {
                "id": "7442",
                "type": "anime",
                "attributes": {
                    "canonicalTitle": "Attack on Titan",
                    "titles": {"en": "Attack on Titan"},
                    "synopsis": "English synopsis from Kitsu.",
                    "subtype": "tv",
                }
            }
        }

        # 1. Russian metadata
        rus_trans = {
            "name": "Атака титанов",
            "overview": "Русское описание сериала.",
            "language": "rus",
        }
        rus_episodes = [
            {"id": 1, "name": "Вам, спустя 2000 лет", "overview": "Описание 1 серии", "aired": "2013-04-07", "seasonNumber": 1, "number": 1}
        ]

        with patch("app.routes.meta.is_valid_user_id", return_value=True), \
             patch("app.routes.install_access.lookup_user_key", return_value=({"uid": "u1", "metadata_language": "rus"}, "token")), \
             patch("app.routes.meta.fetch_kitsu_meta", AsyncMock(return_value=kitsu_mock)), \
             patch("app.routes.meta.resolve_external_ids", return_value=("tt1234567", "267440", None, False)), \
             patch("app.services.tvdb.fetch_tvdb_translation", AsyncMock(return_value=rus_trans)), \
             patch("app.services.tvdb.fetch_tvdb_episodes", AsyncMock(return_value=rus_episodes)), \
             patch("app.routes.meta.fetch_cinemeta_metadata", AsyncMock(return_value={})), \
             patch("app.routes.meta.fetch_provider_overrides", AsyncMock(return_value=(None, None))):

            async with app.test_client() as tc:
                resp = await tc.get("/tok_rus/meta/series/kitsu:7442.json")
                import json
                meta_data = json.loads((await resp.get_data(as_text=True)))["meta"]

                self.assertEqual(meta_data["name"], "Атака титанов")
                self.assertEqual(meta_data["description"], "Русское описание сериала.")
                self.assertEqual(meta_data["videos"][0]["title"], "Вам, спустя 2000 лет")

        # 2. Chinese (Simplified) empty fallback to English
        with patch("app.routes.meta.is_valid_user_id", return_value=True), \
             patch("app.routes.install_access.lookup_user_key", return_value=({"uid": "u2", "metadata_language": "zho"}, "token")), \
             patch("app.routes.meta.fetch_kitsu_meta", AsyncMock(return_value=kitsu_mock)), \
             patch("app.routes.meta.resolve_external_ids", return_value=("tt1234567", "267440", None, False)), \
             patch("app.services.tvdb.fetch_tvdb_translation", AsyncMock(return_value={})), \
             patch("app.services.tvdb.fetch_tvdb_episodes", AsyncMock(return_value=[])), \
             patch("app.routes.meta.fetch_cinemeta_metadata", AsyncMock(return_value={})), \
             patch("app.routes.meta.fetch_provider_overrides", AsyncMock(return_value=(None, None))):

            async with app.test_client() as tc:
                resp = await tc.get("/tok_zho/meta/series/kitsu:7442.json")
                meta_data = json.loads((await resp.get_data(as_text=True)))["meta"]

                self.assertEqual(meta_data["name"], "Attack on Titan")
                self.assertEqual(meta_data["description"], "English synopsis from Kitsu.")


if __name__ == "__main__":
    unittest.main()
