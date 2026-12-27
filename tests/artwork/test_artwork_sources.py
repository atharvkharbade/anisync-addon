import tests  # noqa: F401  isort: skip

import unittest

from app.lib.anilist_covers import best_cover, hd_cover_url
from app.lib.meta_providers import get_effective_meta_providers
from app.routes.catalog import format_catalog_metas


class ArtworkSourcesIndependentTests(unittest.TestCase):
    def test_preset_with_explicit_picks_uses_them(self):
        user = {"metadata_provider": "anilist", "artwork_sources_independent": True,
                "meta_poster_provider": "mal", "meta_backdrop_provider": "fanarttv"}
        eff = get_effective_meta_providers(user)
        self.assertEqual((eff["poster"], eff["backdrop"]), ("mal", "fanarttv"))
        self.assertEqual(eff["synopsis"], "anilist")

    def test_auto_follows_the_preset(self):
        user = {"metadata_provider": "mal", "artwork_sources_independent": True,
                "meta_poster_provider": "auto", "meta_backdrop_provider": "auto"}
        eff = get_effective_meta_providers(user)
        self.assertEqual((eff["poster"], eff["backdrop"]), ("mal", "cinemeta"))

    def test_old_saves_on_a_preset_keep_following_it(self):
        # Saved before the flag existed: the form always posted defaults, so they are not real picks.
        user = {"metadata_provider": "kitsu", "meta_poster_provider": "anilist", "meta_backdrop_provider": "tvdb"}
        eff = get_effective_meta_providers(user)
        self.assertEqual((eff["poster"], eff["backdrop"]), ("kitsu", "cinemeta"))

    def test_custom_keeps_existing_picks_without_the_flag(self):
        user = {"metadata_provider": "custom", "meta_poster_provider": "tvdb", "meta_backdrop_provider": "fanarttv"}
        eff = get_effective_meta_providers(user)
        self.assertEqual((eff["poster"], eff["backdrop"]), ("tvdb", "fanarttv"))

    def test_custom_auto_uses_custom_defaults(self):
        user = {"metadata_provider": "custom", "artwork_sources_independent": True,
                "meta_poster_provider": "auto", "meta_backdrop_provider": "auto"}
        eff = get_effective_meta_providers(user)
        self.assertEqual((eff["poster"], eff["backdrop"]), ("anilist", "cinemeta"))

    def test_bad_value_falls_back_to_preset(self):
        user = {"metadata_provider": "anilist", "artwork_sources_independent": True, "meta_poster_provider": "bogus"}
        self.assertEqual(get_effective_meta_providers(user)["poster"], "anilist")


class TestMetadataProviderCatalogs(unittest.TestCase):
    def test_effective_meta_providers(self):
        self.assertEqual(get_effective_meta_providers({"metadata_provider": "anilist"})["poster"], "anilist")
        self.assertEqual(get_effective_meta_providers({"metadata_provider": "mal"})["poster"], "mal")
        self.assertEqual(get_effective_meta_providers({"metadata_provider": "kitsu"})["poster"], "kitsu")
        self.assertEqual(
            get_effective_meta_providers({"metadata_provider": "custom", "meta_poster_provider": "anilist"})["poster"],
            "anilist",
        )
        self.assertEqual(
            get_effective_meta_providers({"metadata_provider": "custom", "meta_poster_provider": "mal"})["poster"],
            "mal",
        )
        self.assertEqual(get_effective_meta_providers(None)["poster"], "kitsu")

    def test_format_catalog_metas_anilist_poster_override(self):
        user = {"metadata_provider": "anilist", "title_language": "english"}
        item = {
            "id": "kitsu:12345",
            "type": "series",
            "name": "Test Anime",
            "poster": "https://cdn.myanimelist.net/images/anime/123/mal_poster_with_text.jpg",
            "poster_mal": "https://cdn.myanimelist.net/images/anime/123/mal_poster_with_text.jpg",
            "poster_al": "https://s4.anilist.co/file/anilistcdn/media/anime/cover/large/clean_al.jpg",
            "poster_kitsu": "https://media.kitsu.io/anime/poster/12345/large.jpg",
            "mal_id": "123",
            "anilist_id": "456",
        }

        # Discovery catalog: should serve clean AniList poster
        res_disc = format_catalog_metas([item], user, "anime", "anisync_seasonal")
        self.assertEqual(len(res_disc), 1)
        self.assertEqual(
            res_disc[0]["poster"],
            "https://s4.anilist.co/file/anilistcdn/media/anime/cover/large/clean_al.jpg",
        )

        # Recommendations catalog: should serve clean AniList poster
        res_rec = format_catalog_metas([item], user, "anime", "anisync_rec")
        self.assertEqual(len(res_rec), 1)
        self.assertEqual(
            res_rec[0]["poster"],
            "https://s4.anilist.co/file/anilistcdn/media/anime/cover/large/clean_al.jpg",
        )

    def test_format_catalog_metas_mal_poster_preference(self):
        user = {"metadata_provider": "mal", "title_language": "english"}
        item = {
            "id": "kitsu:12345",
            "type": "series",
            "name": "Test Anime",
            "poster": "https://s4.anilist.co/file/anilistcdn/media/anime/cover/large/clean_al.jpg",
            "poster_mal": "https://cdn.myanimelist.net/images/anime/123/mal_poster_with_text.jpg",
            "poster_al": "https://s4.anilist.co/file/anilistcdn/media/anime/cover/large/clean_al.jpg",
            "poster_kitsu": "https://media.kitsu.io/anime/poster/12345/large.jpg",
        }

        res = format_catalog_metas([item], user, "anime", "anisync_seasonal")
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["poster"], "https://cdn.myanimelist.net/images/anime/123/mal_poster_with_text.jpg")

    def test_format_catalog_metas_kitsu_poster_preference(self):
        user = {"metadata_provider": "kitsu", "title_language": "english"}
        item = {
            "id": "kitsu:12345",
            "type": "series",
            "name": "Test Anime",
            "poster": "https://s4.anilist.co/file/anilistcdn/media/anime/cover/large/clean_al.jpg",
            "poster_mal": "https://cdn.myanimelist.net/images/anime/123/mal_poster_with_text.jpg",
            "poster_al": "https://s4.anilist.co/file/anilistcdn/media/anime/cover/large/clean_al.jpg",
            "poster_kitsu": "https://media.kitsu.io/anime/poster/12345/large.jpg",
        }

        res = format_catalog_metas([item], user, "anime", "anisync_seasonal")
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["poster"], "https://media.kitsu.io/anime/poster/12345/large.jpg")

    def test_format_catalog_metas_badge_url_preserved(self):
        user = {"metadata_provider": "anilist", "title_language": "english"}
        badge_url = "https://anisync.test/123/poster/58210_m_22.jpg?url=https%3A%2F%2Fcdn.myanimelist.net%2Fmal.jpg&badge=new&tracker=mal"
        item = {
            "id": "kitsu:12345",
            "type": "series",
            "name": "Test Anime",
            "poster": badge_url,
            "poster_mal": "https://cdn.myanimelist.net/mal.jpg",
            "poster_al": "https://s4.anilist.co/clean.jpg",
        }

        res = format_catalog_metas([item], user, "anime", "comb_watching")
        self.assertEqual(len(res), 1)
        self.assertTrue(
            "https%3A%2F%2Fs4.anilist.co%2Fclean.jpg" in res[0]["poster"]
            or "url=https://s4.anilist.co/clean.jpg" in res[0]["poster"]
        )

    def test_get_al_cover(self):
        from unittest.mock import MagicMock, patch

        from app.lib.meta_providers import get_al_cover

        # None / empty returns ""
        self.assertEqual(get_al_cover(None), "")
        self.assertEqual(get_al_cover(""), "")

        # Mock DB cache hit
        with patch("app.services.db.db.get_collection") as mock_col:
            mock_find = MagicMock()
            mock_find.find_one.return_value = {"anilist_id": 999, "coverImage": "https://s4.anilist.co/999.jpg"}
            mock_col.return_value = mock_find

            self.assertEqual(get_al_cover("999"), "https://s4.anilist.co/999.jpg")
            self.assertEqual(get_al_cover(999), "https://s4.anilist.co/999.jpg")

        # Mock DB cache miss
        with patch("app.services.db.db.get_collection") as mock_col:
            mock_find = MagicMock()
            mock_find.find_one.return_value = None
            mock_col.return_value = mock_find

            self.assertEqual(get_al_cover("888"), "")

    def test_enrich_catalog_metas_artwork_kitsu_cover_and_simkl_fanart(self):
        from app.lib.meta_providers import enrich_catalog_metas_artwork

        items = [
            {
                "id": "kitsu:1234",
                "name": "Kitsu Anime",
                "poster": "https://media.kitsu.io/poster.jpg",
                "coverImage": {"large": "https://media.kitsu.io/cover_16_9.jpg"},
            },
            {
                "id": "simkl:5678",
                "name": "Simkl Anime",
                "poster": "https://simkl.in/poster.jpg",
                "fanart": "https://simkl.in/fanart/5678_medium.jpg",
            },
        ]

        enrich_catalog_metas_artwork(items, None)
        self.assertEqual(items[0].get("background"), "https://media.kitsu.io/cover_16_9.jpg")
        self.assertEqual(items[1].get("background"), "https://simkl.in/fanart/5678_medium.jpg")

    def test_enrich_catalog_metas_artwork_never_uses_portrait_poster_as_background(self):
        from app.lib.meta_providers import enrich_catalog_metas_artwork

        # If background is identical to portrait poster, it must be ignored
        items = [
            {
                "id": "kitsu:99999",
                "name": "No Backdrop Anime",
                "poster": "https://media.kitsu.io/portrait_poster.jpg",
                "background": "https://media.kitsu.io/portrait_poster.jpg",
            }
        ]

        enrich_catalog_metas_artwork(items, None)
        self.assertNotEqual(items[0].get("background"), "https://media.kitsu.io/portrait_poster.jpg")

    def test_enrich_catalog_metas_artwork_anizp_and_cinemeta_cache(self):
        from unittest.mock import MagicMock, patch

        from app.lib.meta_providers import enrich_catalog_metas_artwork

        items = [
            {
                "id": "anilist:16498",
                "name": "Shingeki no Kyojin",
                "anilist_id": "16498",
                "poster": "https://s4.anilist.co/poster.jpg",
            }
        ]

        with patch("app.services.db.db.anizp_meta_cache") as mock_anizp, patch(
            "app.services.db.db.cinemeta_meta_cache"
        ) as mock_cinemeta, patch("app.services.db.db.tvdb_meta_cache") as mock_tvdb, patch(
            "app.services.db.db.fribb_mappings"
        ) as mock_fribb:
            mock_fribb.find.return_value = [
                {"anilist_id": "16498", "kitsu_id": 7442, "imdb_id": "tt2560140", "tvdb_id": "267440"}
            ]
            mock_cinemeta.find.return_value = [
                {"imdb_id": "tt2560140", "data": {"background": "https://images.metahub.space/background/medium/tt2560140/img"}}
            ]
            mock_tvdb.find.return_value = []
            mock_anizp.find.return_value = [
                {
                    "key": "al_16498",
                    "data": {
                        "images": [
                            {"coverType": "Fanart", "url": "https://art.anizip.com/fanart/16498.jpg"},
                            {"coverType": "Clearlogo", "url": "https://art.anizip.com/clearlogo/16498.png"},
                            {"coverType": "Logo", "url": "https://art.anizip.com/icons/16498.png"},  # Should be ignored
                        ],
                        "mappings": {"imdb_id": "tt2560140"},
                    },
                }
            ]

            # Default ("fanart") backdrop: Cinemeta first, same order as the meta detail page
            default_item = dict(items[0])
            enrich_catalog_metas_artwork([default_item], {"metadata_provider": "kitsu"})
            self.assertEqual(default_item.get("background"), "https://images.metahub.space/background/medium/tt2560140/img")
            self.assertEqual(default_item.get("logo"), "https://art.anizip.com/clearlogo/16498.png")

            # TheTVDB backdrop: falls back to ani.zip fanart when TVDB cache is empty
            tvdb_item = dict(items[0])
            enrich_catalog_metas_artwork(
                [tvdb_item], {"metadata_provider": "custom", "meta_backdrop_provider": "tvdb"}
            )
            self.assertEqual(tvdb_item.get("background"), "https://art.anizip.com/fanart/16498.jpg")

            # TheTVDB backdrop: uses native TVDB artwork when cached
            mock_tvdb.find.return_value = [
                {
                    "kind": "tv",
                    "ext_id": "267440",
                    "data": [
                        {"image": "https://artworks.thetvdb.com/official_tvdb.jpg", "type": 3, "width": 1920, "score": 9999}
                    ],
                }
            ]
            tvdb_native_item = dict(items[0])
            enrich_catalog_metas_artwork(
                [tvdb_native_item], {"metadata_provider": "custom", "meta_backdrop_provider": "tvdb"}
            )
            self.assertEqual(tvdb_native_item.get("background"), "https://artworks.thetvdb.com/official_tvdb.jpg")

    def test_anilist_banner_is_last_resort_only(self):
        from unittest.mock import patch

        from app.lib.meta_providers import enrich_catalog_metas_artwork

        banner = "https://s4.anilist.co/file/anilistcdn/media/anime/banner/999999-abc.jpg"
        with patch("app.services.db.db.anizp_meta_cache") as mock_anizp, patch(
            "app.services.db.db.cinemeta_meta_cache"
        ) as mock_cinemeta, patch("app.services.db.db.id_cache") as mock_ids:
            mock_cinemeta.find.return_value = []
            mock_ids.find.return_value = []

            # No other wide artwork: keep the banner rather than leaving the card blank
            mock_anizp.find.return_value = []
            lone = {"id": "anilist:999999", "anilist_id": "999999", "poster": "https://x/p.jpg", "background": banner}
            enrich_catalog_metas_artwork([lone], {"metadata_provider": "kitsu"})
            self.assertEqual(lone.get("background"), banner)

            # Real 16:9 artwork exists: it must win over the banner
            mock_anizp.find.return_value = [
                {"key": "al_999999", "data": {"images": [{"coverType": "Fanart", "url": "https://artworks.thetvdb.com/f.jpg"}]}}
            ]
            rich = {"id": "anilist:999999", "anilist_id": "999999", "poster": "https://x/p.jpg", "background": banner}
            enrich_catalog_metas_artwork([rich], {"metadata_provider": "kitsu"})
            self.assertEqual(rich.get("background"), "https://artworks.thetvdb.com/f.jpg")

            # AniList cover images (portrait) are never used as a background
            mock_anizp.find.return_value = []
            cover = {"id": "anilist:999999", "anilist_id": "999999", "poster": "https://x/p.jpg",
                     "background": "https://s4.anilist.co/file/anilistcdn/media/anime/cover/large/bx999999.jpg"}
            enrich_catalog_metas_artwork([cover], {"metadata_provider": "kitsu"})
            self.assertIsNone(cover.get("background"))

    def test_enrich_catalog_metas_artwork_metahub_fallback(self):
        from app.lib.meta_providers import enrich_catalog_metas_artwork

        items = [
            {
                "id": "tt0038759",
                "name": "Test IMDB Anime",
                "poster": "https://images.metahub.space/poster/medium/tt0038759/img",
                "imdb_id": "tt0038759",
            }
        ]

        enrich_catalog_metas_artwork(items, None)
        self.assertEqual(items[0].get("background"), "https://images.metahub.space/background/medium/tt0038759/img")
        self.assertEqual(items[0].get("logo"), "https://images.metahub.space/logo/medium/tt0038759/img")

    def test_format_catalog_metas_enriches_background_and_logo(self):
        user = {"metadata_provider": "kitsu", "title_language": "english"}
        item = {
            "id": "kitsu:1234",
            "name": "Kitsu Anime",
            "poster": "https://media.kitsu.io/poster.jpg",
            "coverImage": {"large": "https://media.kitsu.io/cover_16_9.jpg"},
            "imdb_id": "tt0038759",
        }

        res = format_catalog_metas([item], user, "anime", "comb_watching")
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["background"], "https://media.kitsu.io/cover_16_9.jpg")
        self.assertEqual(res[0]["logo"], "https://images.metahub.space/logo/medium/tt0038759/img")


BASE = "https://s4.anilist.co/file/anilistcdn/media/anime/cover/"


class AniListCoverTests(unittest.TestCase):
    def test_prefers_extra_large(self):
        cover = {"extraLarge": BASE + "large/bx1-a.png", "large": BASE + "medium/bx1-a.png"}
        self.assertEqual(best_cover(cover), BASE + "large/bx1-a.png")

    def test_upgrades_cached_medium_bx_url(self):
        self.assertEqual(hd_cover_url(BASE + "medium/bx1-a.png"), BASE + "large/bx1-a.png")
        self.assertEqual(best_cover({"large": BASE + "medium/bx1-a.png"}), BASE + "large/bx1-a.png")

    def test_keeps_old_b_covers_that_have_no_large_file(self):
        self.assertEqual(hd_cover_url(BASE + "medium/b18679-x.png"), BASE + "medium/b18679-x.png")

    def test_leaves_other_hosts_and_empty_values(self):
        mal = "https://cdn.myanimelist.net/images/anime/1/1l.jpg"
        self.assertEqual(hd_cover_url(mal), mal)
        self.assertEqual(best_cover(None), "")
        self.assertEqual(best_cover({}), "")
