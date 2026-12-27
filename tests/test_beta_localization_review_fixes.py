"""Regression tests for review fixes on the multi-language / TheTVDB beta work."""

import tests  # noqa: F401  isort: skip

import unittest

from app.lib.languages import get_anizp_language_key, get_tvdb_language_codes, normalize_metadata_language
from app.lib.meta_providers import get_effective_meta_providers
from app.routes.meta.stremio import is_root_tvdb_entry


class TestPortugueseCodes(unittest.TestCase):
    def test_tvdb_pt_is_brazil_and_por_is_portugal(self):
        # TheTVDB /v4/languages: pt = Portuguese - Brazil, por = Portuguese - Portugal
        self.assertEqual(normalize_metadata_language("pt-BR"), "pt")
        self.assertEqual(normalize_metadata_language("pt_br"), "pt")
        self.assertEqual(normalize_metadata_language("pt-PT"), "por")
        self.assertEqual(get_tvdb_language_codes("pt"), ("pt", "por"))
        self.assertEqual(get_tvdb_language_codes("por"), ("por", "pt"))
        self.assertEqual(get_anizp_language_key("pt"), "pt-BR")
        self.assertEqual(get_anizp_language_key("por"), "pt")


class TestAiringProviderKitsu(unittest.TestCase):
    def test_custom_airing_kitsu_is_kept(self):
        user = {"metadata_provider": "custom", "meta_airing_provider": "kitsu"}
        self.assertEqual(get_effective_meta_providers(user)["airing"], "kitsu")


class TestRootTvdbEntry(unittest.TestCase):
    def test_first_season_start_is_root(self):
        eps = {"1": {"seasonNumber": 1, "episodeNumber": 1}, "2": {"seasonNumber": 1, "episodeNumber": 2}}
        self.assertTrue(is_root_tvdb_entry("tv", eps, {}))

    def test_later_season_is_not_root(self):
        # Bleach TYBW Part 2 starts at TVDB S17E14
        eps = {"1": {"seasonNumber": 17, "episodeNumber": 14}}
        self.assertFalse(is_root_tvdb_entry("tv", eps, {}))

    def test_split_cour_inside_season_one_is_not_root(self):
        eps = {"1": {"seasonNumber": 1, "episodeNumber": 13}}
        self.assertFalse(is_root_tvdb_entry("tv", eps, {}))

    def test_movie_is_root(self):
        self.assertTrue(is_root_tvdb_entry("movie", {}, {}))

    def test_sequel_title_without_anizp_seasons_is_not_root(self):
        attrs = {"canonicalTitle": "Shingeki no Kyojin Season 3", "titles": {"en": "Attack on Titan Season 3"}}
        self.assertFalse(is_root_tvdb_entry("tv", {}, attrs))


if __name__ == "__main__":
    unittest.main()


class TestPortugueseEpisodeMerge(unittest.TestCase):
    def test_untranslated_primary_name_does_not_hide_fallback_name(self):
        from app.services.tvdb import _merge_portuguese_episodes

        primary = [{"id": 1, "seasonNumber": 1, "name": "English Placeholder", "overview": ""}]
        fallback = [{"id": 1, "seasonNumber": 1, "name": "Nome em Português", "overview": "Resumo"}]
        merged = _merge_portuguese_episodes(primary, fallback, prefer_fb_overviews=True)
        self.assertEqual(merged[0]["name"], "Nome em Português")

    def test_translated_primary_name_is_kept(self):
        from app.services.tvdb import _merge_portuguese_episodes

        primary = [{"id": 1, "seasonNumber": 1, "name": "Nome BR", "overview": "Resumo BR"}]
        fallback = [{"id": 1, "seasonNumber": 1, "name": "Nome PT", "overview": "Resumo PT"}]
        merged = _merge_portuguese_episodes(primary, fallback, prefer_fb_overviews=True)
        self.assertEqual(merged[0]["name"], "Nome BR")


class TestHandleMetaDeadline(unittest.IsolatedAsyncioTestCase):
    KITSU = {"data": {"id": "42586", "attributes": {"subtype": "movie", "canonicalTitle": "Mugen Ressha-hen", "titles": {}}}}

    async def _call(self, anizp, cinemeta=None):
        import asyncio
        from unittest.mock import AsyncMock, patch

        import app.routes.meta as m

        user = {"uid": "x", "metadata_language": "fra", "metadata_provider": "kitsu"}
        trans = AsyncMock(return_value={"name": "Série parente", "overview": "Résumé de la série"})
        captured = {}

        async def fake_respond(data, max_age=None, stale_while_revalidate=None):
            captured.update(data=data, max_age=max_age)
            return data

        with patch("app.routes.install_access.lookup_user_key", return_value=(user, "token")), patch.object(m, "is_valid_user_id", return_value=True), \
             patch.object(m, "resolve", AsyncMock(return_value=("40456", "112151"))), \
             patch.object(m, "fetch_kitsu_meta", AsyncMock(return_value=self.KITSU)), \
             patch.object(m, "fetch_anizp_metadata", AsyncMock(return_value=anizp)), \
             patch.object(m, "fetch_cinemeta_metadata", cinemeta or AsyncMock(return_value={})), \
             patch.object(m, "resolve_external_ids", return_value=(None, "348545", None, True)), \
             patch.object(m, "fetch_provider_overrides", AsyncMock(return_value=(None, None))), \
             patch.object(m, "get_show_details", AsyncMock(return_value={})), \
             patch.object(m, "respond_with", side_effect=fake_respond), \
             patch("app.services.tvdb.fetch_tvdb_translation", trans), \
             patch("app.services.db.get_user_anime_meta_status", return_value=None):
            await m.handle_meta.__wrapped__("x", "movie", "kitsu:42586") if hasattr(m.handle_meta, "__wrapped__") else await m.handle_meta("x", "movie", "kitsu:42586")
        return captured, trans

    async def test_movie_without_imdb_never_uses_parent_series_translation(self):
        captured, trans = await self._call({"mappings": {"thetvdb_id": 348545}})
        trans.assert_not_called()
        self.assertNotEqual(captured["data"]["meta"].get("name"), "Série parente")
        self.assertEqual(captured["max_age"], 86400)

    async def test_timed_out_upstream_gets_short_cache(self):
        import asyncio
        from unittest.mock import AsyncMock, patch

        import app.routes.meta as m

        async def slow_anizp(**kwargs):
            await asyncio.sleep(5)
            return {}

        with patch.object(m, "fetch_anizp_metadata", side_effect=slow_anizp):
            captured, _ = await self._call_raw(m)
        self.assertEqual(captured["max_age"], 300)

    async def _call_raw(self, m):
        from unittest.mock import AsyncMock, patch

        user = {"uid": "x", "metadata_language": "eng", "metadata_provider": "kitsu"}
        captured = {}

        async def fake_respond(data, max_age=None, stale_while_revalidate=None):
            captured.update(data=data, max_age=max_age)
            return data

        with patch("app.routes.install_access.lookup_user_key", return_value=(user, "token")), patch.object(m, "is_valid_user_id", return_value=True), \
             patch.object(m, "resolve", AsyncMock(return_value=("40456", "112151"))), \
             patch.object(m, "fetch_kitsu_meta", AsyncMock(return_value=self.KITSU)), \
             patch.object(m, "fetch_cinemeta_metadata", AsyncMock(return_value={})), \
             patch.object(m, "resolve_external_ids", return_value=(None, None, None, True)), \
             patch.object(m, "fetch_provider_overrides", AsyncMock(return_value=(None, None))), \
             patch.object(m, "get_show_details", AsyncMock(return_value={})), \
             patch.object(m, "respond_with", side_effect=fake_respond), \
             patch("app.services.db.get_user_anime_meta_status", return_value=None):
            await m.handle_meta.__wrapped__("x", "movie", "kitsu:42586") if hasattr(m.handle_meta, "__wrapped__") else await m.handle_meta("x", "movie", "kitsu:42586")
        return captured, None
