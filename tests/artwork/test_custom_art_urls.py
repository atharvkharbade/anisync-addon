import tests  # noqa: F401  isort: skip

import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit

import mongomock

from app.lib.art_patterns import fill_art_pattern, validate_art_pattern
from app.routes.catalog.formatting import format_catalog_metas
from app.routes.meta.fetchers import resolve_external_ids
from app.routes.meta.stremio import map_kitsu_to_stremio
from app.routes.ui.config_form import handle_configure_form
from app.services.db import get_cached_ids_by_mal_bulk
from app.services.poster.custom import build_custom_poster_url

CATALOG = "anisync_trending"
ART = "https://images.example"
OLD = "https://old.example"
TMDB_MAPPING = {"tmdb_id": "12", "tmdb_tv_id": "34", "tmdb_movie_id": "56"}


class TestArtPatterns(unittest.IsolatedAsyncioTestCase):
    def test_url_validation_and_encoding(self):
        field = "custom_background_pattern"
        for url in (
            "http://example.com/{mal_id}", "https://{mal_id}.com/x", "https://user@host/x",
            "https://host:444/x", "https://host/{unknown}", "https://host/{episode}",
            "https://host/{mal_id", "https://host/" + "x" * 500, "https:///missing-host",
        ):
            with self.subTest(url=url):
                with self.assertRaisesRegex(ValueError, "Background URL pattern"):
                    validate_art_pattern(field, url)
        url = validate_art_pattern(field, " https://example.com:443/{mal_id}?title={kitsu_id} ")
        self.assertEqual(fill_art_pattern(url, {"mal_id": "a/b", "kitsu_id": "x? y"}), "https://example.com:443/a%2Fb?title=x%3F%20y")
        self.assertIsNone(fill_art_pattern(url, {"mal_id": "a"}))
        self.assertEqual(validate_art_pattern(field, " "), "")
        self.assertEqual(build_custom_poster_url("https://example.com/{mal_id}", mal_id="a/b"), "https://example.com/a/b")

    async def test_reject_invalid_configure_change_and_keep_previous_value(self):
        user = {"uid": "fixture", "custom_logo_pattern": ART + "/{tmdb_id}"}
        with patch("app.routes.ui.config_form._save_preferences") as save:
            result, status = await handle_configure_form(user, {"custom_logo_pattern": "https://example.com/{episode}"})
        self.assertEqual(status, 400)
        self.assertIn("Logo URL pattern", result["message"])
        self.assertEqual(user["custom_logo_pattern"], ART + "/{tmdb_id}")
        save.assert_not_called()

    async def test_save_and_clear_patterns_with_any_poster_provider(self):
        users = mongomock.MongoClient().test.users
        user = {"uid": "fixture", "manifest_token": "fixture-token", "allow_legacy_uid": False, "is_guest": True}
        users.insert_one(dict(user))
        field = "custom_logo_pattern"
        pattern = ART + "/{tmdb_id}"
        with (
            patch("app.routes.ui.config_form.users_collection", users),
            patch("app.routes.ui.config_form.invalidate_user_watchlist_cache"),
        ):
            await handle_configure_form(user, {field: f" {pattern} "})
            self.assertEqual(users.find_one({"uid": "fixture"})[field], pattern)
            await handle_configure_form(user, {field: " "})
        self.assertNotIn(field, users.find_one({"uid": "fixture"}))

    def test_catalog_patterns_keep_fields_separate_and_leave_custom_urls_out_of_badges(self):
        db = mongomock.MongoClient().test
        db.fribb_mappings.insert_many([
            {"kitsu_id": 7, "mal_id": "42", "tvdb_id": "1", "tvdb_season": 2, **TMDB_MAPPING},
            {"kitsu_id": 8, "mal_id": "43", **TMDB_MAPPING},
        ])
        url = OLD + "/poster.jpg"
        badge = f"https://addon.example/user/poster/7.jpg?{urlencode({'url': url, 'badge': 'new'})}"
        card = {"id": "kitsu:7", "name": "Title Season 2", "type": "series", "poster": badge, "background": OLD + "/bg.jpg"}
        movie = {"id": "kitsu:8", "name": "Movie", "type": "movie", "poster": url}
        user = {
            "custom_background_pattern": ART + "/bg/{kitsu_id}",
            "custom_logo_pattern": ART + "/logo/{tmdb_id}",
            "custom_landscape_pattern": ART + "/land/{mal_id}/{season}",
        }
        with (
            patch("app.services.db.db", db),
            patch("app.lib.meta_providers._schedule_bg"),
            patch("app.services.poster.get_poster_url", side_effect=lambda **kwargs: kwargs["fallback_poster"]),
        ):
            series, film = format_catalog_metas([card, movie], user, "series", CATALOG)
            self.assertEqual(series["id"], "kitsu:7")
            self.assertEqual(series["background"], ART + "/bg/7")
            self.assertEqual(series["logo"], ART + "/logo/34")
            self.assertEqual(series["landscape_poster"], ART + "/land/42/2")
            self.assertEqual(series["poster"], badge)
            self.assertEqual(film["logo"], ART + "/logo/56")

            user["catalog_configs"] = {CATALOG: {"shape": "landscape"}}
            landscape = format_catalog_metas([card], user, "series", CATALOG)[0]
            self.assertEqual(landscape["poster"], ART + "/land/42/2")
            self.assertEqual(landscape["background"], landscape["poster"])
            self.assertEqual(landscape["portrait_poster"], badge)

            user["custom_landscape_pattern"] = ART + "/{anilist_id}"
            for poster in (url, badge):
                fallback = format_catalog_metas([{**card, "poster": poster}], user, "series", CATALOG)[0]
                self.assertNotIn(ART, fallback["landscape_poster"])
                self.assertEqual(fallback["background"], fallback["landscape_poster"])
                if poster == badge:
                    self.assertEqual(parse_qs(urlsplit(fallback["poster"]).query)["url"], [OLD + "/bg.jpg"])

    def test_detail_switches_tmdb_type_and_uses_mapped_numbering(self):
        db = mongomock.MongoClient().test
        db.fribb_mappings.insert_one({"kitsu_id": 7, "tvdb_season": 2, "imdb_id": "tt1234567", **TMDB_MAPPING})
        with patch("app.services.db.db", db), patch("app.services.db.get_cached_ids", return_value={}) as cache:
            ids = {}
            resolve_external_ids("7", {}, "tv", art_ids=ids)
            movie_ids = {}
            resolve_external_ids("7", {}, "movie", art_ids=movie_ids)
            self.assertEqual(cache.call_count, 2)
        self.assertEqual(ids["tmdb_id"], "34")
        self.assertEqual(movie_ids["tmdb_id"], "56")

        # Ids that only AniZip knows still fill the placeholders.
        anizp_only = {"mappings": {"imdb_id": "tt7654321", "thetvdb_id": 999}}
        db.fribb_mappings.insert_one({"kitsu_id": 8})
        with patch("app.services.db.db", db), patch("app.services.db.get_cached_ids", return_value={}):
            only_ids = {}
            resolve_external_ids("8", anizp_only, "tv", art_ids=only_ids)
        self.assertEqual(only_ids["imdb_id"], "tt7654321")
        self.assertEqual(str(only_ids["tvdb_id"]), "999")

        kitsu = {"data": {"id": "7", "attributes": {
            "canonicalTitle": "Title Season 2", "subtype": "tv", "episodeCount": 2,
            "coverImage": {"original": OLD + "/bg.jpg"},
        }}}
        anizip = {"episodes": {
            "1": {"seasonNumber": 2, "episodeNumber": 7, "absoluteEpisodeNumber": 19, "image": OLD + "/episode1.jpg"},
            "2": {"seasonNumber": 0, "episodeNumber": 1, "image": OLD + "/special.jpg"},
        }}
        patterns = {
            "background": ART + "/bg/{season}",
            "logo": ART + "/logo/{tmdb_id}",
            "thumbnail": ART + "/{imdb_id}/S{season}E{episode}/{absolute_episode}/{entry_episode}",
        }
        meta = map_kitsu_to_stremio(kitsu, "kitsu:7", anizp_data=anizip, art_ids=ids, art_patterns=patterns)
        self.assertEqual(meta["background"], ART + "/bg/2")
        self.assertEqual(meta["logo"], ART + "/logo/34")
        self.assertEqual(meta["videos"][0]["id"], "kitsu:7:1")
        self.assertEqual(meta["videos"][0]["thumbnail"], ART + "/tt1234567/S2E7/19/1")
        self.assertEqual(meta["videos"][1]["thumbnail"], OLD + "/special.jpg")


PATTERN = "https://posters.example/{imdb_id}.jpg"


class TestPosterUrlMerge(unittest.IsolatedAsyncioTestCase):
    async def _save(self, stored, form):
        users = mongomock.MongoClient().test.users
        users.insert_one({"uid": "fixture", "manifest_token": "fixture-token", "allow_legacy_uid": False,
                          "is_guest": True, **stored})
        user = users.find_one({"uid": "fixture"}, {"_id": 0})
        with (
            patch("app.routes.ui.config_form.users_collection", users),
            patch("app.routes.ui.config_form.invalidate_user_watchlist_cache"),
        ):
            await handle_configure_form(user, form)
        return users.find_one({"uid": "fixture"})

    async def test_poster_url_switches_provider_to_custom(self):
        # The dropdown is disabled while a Poster URL is set, so only the pattern is posted.
        saved = await self._save({"poster_provider": "rpdb"}, {"custom_poster_pattern": f" {PATTERN} "})
        self.assertEqual(saved["poster_provider"], "custom")
        self.assertEqual(saved["custom_poster_pattern"], PATTERN)

    async def test_clearing_poster_url_uses_dropdown(self):
        stored = {"poster_provider": "custom", "custom_poster_pattern": PATTERN}
        saved = await self._save(stored, {"poster_provider": "top_poster", "custom_poster_pattern": ""})
        self.assertEqual(saved["poster_provider"], "top_poster")
        self.assertNotIn("custom_poster_pattern", saved)
        saved = await self._save(stored, {"custom_poster_pattern": ""})
        self.assertEqual(saved["poster_provider"], "none")

    async def test_provider_values(self):
        saved = await self._save({"poster_provider": "none"}, {"poster_provider": "custom", "custom_poster_pattern": ""})
        self.assertEqual(saved["poster_provider"], "custom")
        saved = await self._save({"poster_provider": "custom"}, {"poster_provider": "none", "custom_poster_pattern": PATTERN})
        self.assertEqual(saved["poster_provider"], "none")
        self.assertEqual(saved["custom_poster_pattern"], PATTERN)
        saved = await self._save({"poster_provider": "none"}, {"poster_provider": "bogus"})
        self.assertEqual(saved["poster_provider"], "none")
        saved = await self._save({"poster_provider": "btttr"}, {"poster_provider": "btttr"})
        self.assertEqual(saved["poster_provider"], "btttr")


class TestCustomPosters(unittest.TestCase):

    def test_custom_poster_provider_without_western_ids(self):
        """Custom poster provider should substitute tracker IDs and {id} without requiring Western IDs."""
        from app.services.poster.custom import build_custom_poster_url
        pattern = "https://example.com/poster/{mal_id}.jpg"
        url = build_custom_poster_url(pattern, mal_id="154587")
        self.assertEqual(url, "https://example.com/poster/154587.jpg")

        pattern_generic = "https://example.com/{id}.png"
        url_generic = build_custom_poster_url(pattern_generic, kitsu_id="1234")
        self.assertEqual(url_generic, "https://example.com/1234.png")

        pattern_simkl = "https://example.com/{simkl_id}.png"
        url_simkl = build_custom_poster_url(pattern_simkl, simkl_id="99999")
        self.assertEqual(url_simkl, "https://example.com/99999.png")

    def test_cached_ids_bulk_lookup(self):
        """Bulk lookup should return a dictionary without crashing on empty or string inputs."""
        res_empty = get_cached_ids_by_mal_bulk([])
        self.assertEqual(res_empty, {})

        # Test with known IDs (even if not in DB, should return dict safely)
        res = get_cached_ids_by_mal_bulk(["1", "20", "invalid_id"])
        self.assertIsInstance(res, dict)


class TestPatternValidation(unittest.IsolatedAsyncioTestCase):

    async def test_custom_poster_pattern_validation(self):
        invalid_urls = [
            "http://example.com/{kitsu_id}.jpg",
            "javascript:alert(1)",
            "https://host:8080/{kitsu_id}.jpg",
            "https://u:p@host/{kitsu_id}.jpg",
            "https://img.example/{bad_placeholder}.jpg",
            "https://img.example/{kitsu_id}/{season}.jpg",
        ]
        for bad in invalid_urls:
            with self.subTest(bad=bad):
                user = {"uid": "u1", "custom_poster_pattern": "https://old.example/{imdb_id}.jpg"}
                with patch("app.routes.ui.config_form._save_preferences") as save:
                    result, status = await handle_configure_form(user, {"custom_poster_pattern": bad})
                self.assertEqual(status, 400)
                self.assertIn("Poster URL pattern", result["message"])
                save.assert_not_called()

        users = mongomock.MongoClient().test.users
        base_user = {"uid": "u1", "manifest_token": "tok", "allow_legacy_uid": False, "is_guest": True, "poster_provider": "none"}
        users.insert_one(dict(base_user))
        with (
            patch("app.routes.ui.config_form.users_collection", users),
            patch("app.routes.ui.config_form.invalidate_user_watchlist_cache"),
        ):
            # Supported placeholders save cleanly and switch poster_provider to custom when omitted
            for valid in (
                "https://img.example/{imdb_id}.jpg",
                "https://cdn.example/{shape}/{endpoint}/{tmdb_id}/{tvdb_id}/{kitsu_id}/{mal_id}/{anilist_id}/{id}.jpg",
            ):
                cur = users.find_one({"uid": "u1"}, {"_id": 0})
                res = await handle_configure_form(cur, {"custom_poster_pattern": f" {valid} "})
                self.assertIsNone(res)
                saved = users.find_one({"uid": "u1"})
                self.assertEqual(saved["custom_poster_pattern"], valid)
                self.assertEqual(saved["poster_provider"], "custom")

            # Empty clears custom_poster_pattern and resets poster_provider from custom to none
            cur = users.find_one({"uid": "u1"}, {"_id": 0})
            res = await handle_configure_form(cur, {"custom_poster_pattern": ""})
            self.assertIsNone(res)
            cleared = users.find_one({"uid": "u1"})
            self.assertNotIn("custom_poster_pattern", cleared)
            self.assertEqual(cleared["poster_provider"], "none")
