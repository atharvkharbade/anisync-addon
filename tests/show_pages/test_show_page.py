import tests  # noqa: F401  isort: skip

import asyncio
import unittest
from unittest.mock import patch

import app.routes.meta as meta_pkg
from app.routes.meta.fetchers import apply_metadata_provider_override, clean_imdb_id
from app.routes.meta.headers import (
    build_expired_trackers_notice,
    build_filler_arc_header,
    build_next_airing_header,
    build_user_status_header,
)
from app.routes.meta.stremio import map_kitsu_to_stremio


class TestMetaSubpackage(unittest.IsolatedAsyncioTestCase):
    def test_reexports_on_meta_package_root(self):
        """Verify 100% backward compatibility of exports on app.routes.meta."""
        expected_symbols = [
            "meta_bp",
            "clean_imdb_id",
            "fetch_anizp_metadata",
            "fetch_cinemeta_metadata",
            "fetch_kitsu_meta",
            "apply_metadata_provider_override",
            "build_user_status_header",
            "build_next_airing_header",
            "build_filler_arc_header",
            "build_expired_trackers_notice",
            "map_kitsu_to_stremio",
            "handle_root_meta",
            "handle_meta",
        ]
        for sym in expected_symbols:
            self.assertTrue(hasattr(meta_pkg, sym), f"Missing symbol {sym} on app.routes.meta")

    def test_clean_imdb_id(self):
        self.assertIsNone(clean_imdb_id(None))
        self.assertIsNone(clean_imdb_id(""))
        self.assertEqual(clean_imdb_id("tt1234567"), "tt1234567")
        self.assertEqual(clean_imdb_id(["tt1234567"]), "tt1234567")
        self.assertEqual(clean_imdb_id("['tt1234567']"), "tt1234567")
        self.assertEqual(clean_imdb_id('["tt7654321"]'), "tt7654321")

    def test_build_user_status_header(self):
        with patch("app.services.db.get_user_anime_meta_status") as mock_status:
            mock_status.return_value = {
                "status": "watching",
                "progress": 12,
                "total_episodes": 24,
                "score": 9,
            }
            hdr = asyncio.run(build_user_status_header(None, "u1", "100", "200", "300"))
            self.assertEqual(hdr, "[Status: Watching • Progress: 12/24 Ep • Your Rating: 9/10]")

            mock_status.return_value = None
            self.assertIsNone(asyncio.run(build_user_status_header(None, "u1", None, None, None)))

    def test_build_next_airing_header(self):
        # AniList next airing
        al_data = {
            "status": "RELEASING",
            "nextAiringEpisode": {
                "episode": 5,
                "timeUntilAiring": 7200,  # 2 hours
            },
        }
        hdr = build_next_airing_header(anilist_data=al_data)
        self.assertEqual(hdr, "[Next Airing: Episode 5 releases in 2h]")

        # Finished anime should return None
        al_finished = {"status": "FINISHED", "nextAiringEpisode": {"episode": 1, "timeUntilAiring": 100}}
        self.assertIsNone(build_next_airing_header(anilist_data=al_finished))

        # MAL broadcasting slot
        mal_data = {
            "status": "Currently Airing",
            "broadcast": {"day": "Sundays", "time": "23:00"},
        }
        hdr_mal = build_next_airing_header(mal_data=mal_data)
        self.assertEqual(hdr_mal, "[Next Airing: Broadcasts Sundays at 23:00 JST]")

    def test_build_filler_arc_header(self):
        # AniZip episode filler
        anizp = {
            "episodes": {
                "1": {"isFiller": False},
                "2": {"isFiller": True},
                "3": {"isFiller": True},
                "4": {"isFiller": False},
            }
        }
        # Currently watching Ep 2
        hdr = build_filler_arc_header(anizp, watched_progress=2)
        self.assertEqual(hdr, "[Current Filler Arc: Episodes 2–3]")

        # Upcoming filler when watching Ep 1
        anizp_upcoming = {
            "episodes": {
                "10": {"isFiller": True},
            }
        }
        hdr_up = build_filler_arc_header(anizp_upcoming, watched_progress=5)
        self.assertEqual(hdr_up, "[Upcoming Filler Episode: Ep 10]")

    def test_build_expired_trackers_notice(self):
        self.assertIsNone(build_expired_trackers_notice(None))
        user = {"anilist_token_expired": True}
        notice = build_expired_trackers_notice(user)
        self.assertIn("AniList", notice)
        self.assertIn("session has expired", notice)

    def test_map_kitsu_to_stremio(self):
        kitsu_data = {
            "data": {
                "id": "1234",
                "attributes": {
                    "canonicalTitle": "Frieren",
                    "titles": {"en": "Frieren: Beyond Journey's End"},
                    "synopsis": "An elf mage journeys.",
                    "subtype": "tv",
                    "episodeCount": 2,
                    "posterImage": {"large": "https://example.com/poster.jpg"},
                },
            },
            "included": [
                {
                    "type": "episodes",
                    "attributes": {
                        "number": 1,
                        "canonicalTitle": "The Journey's End",
                        "airdate": "2023-09-29",
                    },
                },
                {
                    "type": "episodes",
                    "attributes": {
                        "number": 2,
                        "canonicalTitle": "It Didn't Have to Be Magic...",
                        "airdate": "2023-09-29",
                    },
                },
            ],
        }
        meta = map_kitsu_to_stremio(kitsu_data, meta_id="kitsu:1234", title_language="english")
        self.assertEqual(meta["name"], "Frieren: Beyond Journey's End")
        self.assertEqual(meta["type"], "series")
        self.assertEqual(len(meta["videos"]), 2)
        self.assertEqual(meta["videos"][0]["id"], "kitsu:1234:1")
        self.assertEqual(meta["videos"][0]["title"], "The Journey's End")

    async def test_apply_metadata_provider_override(self):
        meta = {"description": "Kitsu desc", "poster": "kitsu.jpg"}
        user = {"meta_synopsis_provider": "kitsu", "meta_poster_provider": "kitsu"}
        mal_ret, al_ret = await apply_metadata_provider_override(meta, user, mal_id="20", anilist_id="20")
        self.assertEqual(meta["description"], "Kitsu desc")

    def test_unreleased_episode_suppresses_cinemeta_in_favor_of_backdrop(self):
        kitsu_data = {
            "data": {
                "id": "9999",
                "attributes": {
                    "canonicalTitle": "Test Anime",
                    "subtype": "tv",
                    "status": "current",
                    "episodeCount": 2,
                },
            },
            "included": [
                {"type": "episodes", "attributes": {"number": 1, "canonicalTitle": "Ep 1", "airdate": "2026-09-01"}},
                {"type": "episodes", "attributes": {"number": 2, "canonicalTitle": "Ep 2", "airdate": "2099-01-01"}},
            ],
        }
        cinemeta_data = {
            "background": "https://images.metahub.space/background/show.jpg",
            "videos": [
                {"season": 1, "episode": 1, "released": "2026-09-01T00:00:00.000Z", "thumbnail": "https://episodes.metahub.space/tt/1/1/w780.jpg"},
                {"season": 1, "episode": 2, "released": "2099-01-01T00:00:00.000Z", "thumbnail": "https://episodes.metahub.space/tt/1/2/w780.jpg"},
            ],
        }
        meta = map_kitsu_to_stremio(kitsu_data, meta_id="kitsu:9999", cinemeta_data=cinemeta_data)
        # Released Ep 1 keeps Cinemeta thumbnail
        self.assertEqual(meta["videos"][0]["thumbnail"], "https://episodes.metahub.space/tt/1/1/w780.jpg")
        # Future Ep 2 suppresses Cinemeta Metahub link to avoid 404, falling back to backdrop
        self.assertEqual(meta["videos"][1]["thumbnail"], "https://images.metahub.space/background/show.jpg")

    def test_unreleased_episode_preserves_anizip_advance_preview_stills(self):
        kitsu_data = {
            "data": {
                "id": "8888",
                "attributes": {
                    "canonicalTitle": "Supermarket Anime",
                    "subtype": "tv",
                    "status": "current",
                    "episodeCount": 1,
                },
            },
            "included": [
                {"type": "episodes", "attributes": {"number": 1, "canonicalTitle": "Ep 1", "airdate": "2099-01-01"}},
            ],
        }
        cinemeta_data = {
            "background": "https://images.metahub.space/background/supermarket.jpg",
            "videos": [
                {"season": 1, "episode": 1, "released": "2099-01-01T00:00:00.000Z", "thumbnail": "https://episodes.metahub.space/tt/1/1/w780.jpg"},
            ],
        }
        anizp_data = {
            "episodes": {
                "1": {
                    "image": "https://artworks.thetvdb.com/banners/v4/episode/11824854/screencap/preview.jpg",
                    "seasonNumber": 1,
                    "airdate": "2099-01-01",
                }
            }
        }
        meta = map_kitsu_to_stremio(kitsu_data, meta_id="kitsu:8888", cinemeta_data=cinemeta_data, anizp_data=anizp_data)
        # Advance TVDB/AniZip screencap is preserved even if the episode is in the future
        self.assertEqual(meta["videos"][0]["thumbnail"], "https://artworks.thetvdb.com/banners/v4/episode/11824854/screencap/preview.jpg")

    def test_build_filler_arc_header_next_ep(self):
        # Episodes 5, 6, 7 are filler
        anizp_data = {
            "episodes": {
                "5": {"filler": True},
                "6": {"filler": True},
                "7": {"filler": True},
            }
        }
        # When user watched 4 episodes, next ep is 5 -> in filler arc!
        header = build_filler_arc_header(anizp_data, watched_progress=4)
        self.assertEqual(header, "[Current Filler Arc: Episodes 5–7]")

        # When user watched 7 episodes, next ep is 8 -> not in filler arc!
        header_done = build_filler_arc_header(anizp_data, watched_progress=7)
        self.assertIsNone(header_done)

    def test_logo_fallback_metahub_when_cinemeta_has_no_logo(self):
        kitsu_data = {
            "data": {
                "id": "1111",
                "attributes": {
                    "canonicalTitle": "Logo Test Anime",
                    "subtype": "tv",
                },
            }
        }
        # cinemeta has data (e.g. background) but no logo
        cinemeta_data = {
            "background": "https://images.metahub.space/background/test.jpg"
        }
        anizp_data = {
            "mappings": {
                "imdb_id": "tt9999999"
            }
        }
        meta = map_kitsu_to_stremio(kitsu_data, meta_id="kitsu:1111", cinemeta_data=cinemeta_data, anizp_data=anizp_data)
        self.assertEqual(meta.get("logo"), "https://images.metahub.space/logo/medium/tt9999999/img")

    def test_multiseason_anime_partial_anizip_episodes_uses_correct_season(self):
        # Tokyo Revengers case: anime started in 2026, anizp only has eps 1-4 with seasonNumber=4
        kitsu_data = {
            "data": {
                "id": "48960",
                "attributes": {
                    "canonicalTitle": "Tokyo Revengers: Santen Sensou-hen",
                    "subtype": "tv",
                    "status": "current",
                    "episodeCount": 6,
                    "startDate": "2026-10-02",
                },
            }
        }
        anizp_data = {
            "episodes": {
                "1": {"seasonNumber": 4, "airdate": "2026-10-03"},
                "2": {"seasonNumber": 4, "airdate": "2026-10-10"},
                "3": {"seasonNumber": 4, "airdate": "2026-10-17"},
                "4": {"seasonNumber": 4, "airdate": "2026-10-24"},
                # Episodes 5 and 6 are missing from AniZip
            }
        }
        cinemeta_data = {
            "videos": [
                # Season 1 from 2021
                {"season": 1, "episode": 5, "released": "2021-05-08T16:15:00.000Z", "thumbnail": "https://episodes.metahub.space/tt/1/5/w780.jpg"},
                {"season": 1, "episode": 6, "released": "2021-05-15T16:15:00.000Z", "thumbnail": "https://episodes.metahub.space/tt/1/6/w780.jpg"},
                # Season 4 from 2026
                {"season": 4, "episode": 5, "released": "2026-10-30T16:15:00.000Z", "thumbnail": "https://episodes.metahub.space/tt/4/5/w780.jpg"},
                {"season": 4, "episode": 6, "released": "2026-11-06T16:15:00.000Z", "thumbnail": "https://episodes.metahub.space/tt/4/6/w780.jpg"},
            ]
        }
        meta = map_kitsu_to_stremio(kitsu_data, meta_id="kitsu:48960", cinemeta_data=cinemeta_data, anizp_data=anizp_data)
        videos = meta.get("videos", [])
        self.assertEqual(len(videos), 6)
        # Episodes 1-4 got their 2026 air dates
        self.assertEqual(videos[0]["released"], "2026-10-03T00:00:00Z")
        self.assertEqual(videos[3]["released"], "2026-10-24T00:00:00Z")
        # Episodes 5 and 6 must match Season 4 (2026), NOT Season 1 (2021)
        self.assertEqual(videos[4]["released"], "2026-10-30T16:15:00.000Z")
        self.assertEqual(videos[5]["released"], "2026-11-06T16:15:00.000Z")

    def test_sequel_anime_trailing_digit_season_resolution(self):
        # Ranma 1/2 (2024) 3: title ends in ' 3', startDate in 2026, anizp has 0 episodes
        kitsu_data = {
            "data": {
                "id": "50626",
                "attributes": {
                    "canonicalTitle": "Ranma 1/2 (2024) 3",
                    "subtype": "tv",
                    "status": "current",
                    "episodeCount": 2,
                    "startDate": "2026-10-03",
                },
            }
        }
        cinemeta_data = {
            "videos": [
                # Season 1 from 2024
                {"season": 1, "episode": 1, "released": "2024-10-05T16:00:00.000Z"},
                {"season": 1, "episode": 2, "released": "2024-10-12T16:00:00.000Z"},
                # Season 3 from 2026
                {"season": 3, "episode": 1, "released": "2026-10-03T16:00:00.000Z"},
                {"season": 3, "episode": 2, "released": "2026-10-10T16:00:00.000Z"},
            ]
        }
        meta = map_kitsu_to_stremio(kitsu_data, meta_id="kitsu:50626", cinemeta_data=cinemeta_data)
        videos = meta.get("videos", [])
        # Cinemeta timestamps keep their real air time
        self.assertEqual(videos[0]["released"], "2026-10-03T16:00:00.000Z")
        self.assertEqual(videos[1]["released"], "2026-10-10T16:00:00.000Z")

    def test_unreleased_sequel_without_season_keeps_released_none(self):
        # A sequel anime where Cinemeta only has Season 1 from years ago and no dates for S2
        kitsu_data = {
            "data": {
                "id": "99991",
                "attributes": {
                    "canonicalTitle": "Ao no Hako 2nd Season",
                    "subtype": "tv",
                    "status": "unreleased",
                    "episodeCount": 3,
                    "startDate": "2026-10-01",
                },
            }
        }
        cinemeta_data = {
            "videos": [
                {"season": 1, "episode": 1, "released": "2024-10-01T00:00:00.000Z"},
                {"season": 1, "episode": 2, "released": "2024-10-08T00:00:00.000Z"},
                {"season": 1, "episode": 3, "released": "2024-10-15T00:00:00.000Z"},
            ]
        }
        meta = map_kitsu_to_stremio(kitsu_data, meta_id="kitsu:99991", cinemeta_data=cinemeta_data)
        videos = meta.get("videos", [])
        # Never fall back to Season 1 for a 2nd season anime
        for v in videos:
            self.assertIsNone(v["released"])

    def test_candidate_airdate_prior_to_anime_premiere_rejected(self):
        # Candidate date from 2021 when anime started in 2026
        kitsu_data = {
            "data": {
                "id": "99992",
                "attributes": {
                    "canonicalTitle": "Future Arc Anime",
                    "subtype": "tv",
                    "episodeCount": 1,
                    "startDate": "2026-05-01",
                },
            },
            "included": [
                # Bogus airdate in 2021
                {"type": "episodes", "attributes": {"number": 1, "airdate": "2021-05-01"}},
            ],
        }
        meta = map_kitsu_to_stremio(kitsu_data, meta_id="kitsu:99992")
        self.assertIsNone(meta["videos"][0]["released"])

    def test_pick_backdrop_priority_and_fallback(self):
        from app.lib.meta_providers import pick_backdrop

        sources = {
            "cinemeta": "https://metahub/cin.jpg",
            "tvdb": "https://tvdb/fanart.jpg",
            "kitsu": "https://kitsu/cover.jpg",
        }

        # 1. TVDB preference selects TVDB
        self.assertEqual(pick_backdrop("tvdb", sources), "https://tvdb/fanart.jpg")
        # 2. Fanart preference selects Cinemeta
        self.assertEqual(pick_backdrop("fanart", sources), "https://metahub/cin.jpg")
        # 3. Kitsu preference selects Kitsu
        self.assertEqual(pick_backdrop("kitsu", sources), "https://kitsu/cover.jpg")

        # 4. Fallback when first choice is missing
        sources_no_tvdb = {"cinemeta": "https://metahub/cin.jpg", "tvdb": None, "kitsu": "https://kitsu/cover.jpg"}
        self.assertEqual(pick_backdrop("tvdb", sources_no_tvdb), "https://metahub/cin.jpg")

        # 5. Extras fallback
        sources_empty = {"cinemeta": None, "tvdb": None, "kitsu": None}
        extras = [None, "https://simkl/fanart.jpg"]
        self.assertEqual(pick_backdrop("tvdb", sources_empty, extras=extras), "https://simkl/fanart.jpg")

        # 6. Disallow matching poster
        self.assertEqual(
            pick_backdrop("tvdb", sources, disallow="https://tvdb/fanart.jpg"),
            "https://metahub/cin.jpg",
        )

    def test_get_effective_meta_providers_maps_anilist_to_tvdb(self):
        from app.lib.meta_providers import get_effective_meta_providers

        user = {
            "metadata_provider": "custom",
            "meta_backdrop_provider": "anilist",
        }
        effective = get_effective_meta_providers(user)
        self.assertEqual(effective["backdrop"], "tvdb")

    def test_catalog_enrichment_demotes_anilist_banners(self):
        from app.lib.meta_providers import enrich_catalog_metas_artwork

        banner = "https://s4.anilist.co/file/anilistcdn/media/anime/banner/100-test.jpg"

        def item(**extra):
            return {"id": "kitsu:99999999", "type": "series", "bannerImage": banner, "background": banner,
                    "poster": "https://example.com/poster.jpg", **extra}

        # The 4.75 ultra-wide banner loses to any real 16:9 artwork...
        with_cover = [item(coverImage={"original": "https://media.kitsu.app/cover.jpg"})]
        enrich_catalog_metas_artwork(with_cover, user={"meta_backdrop_provider": "tvdb"})
        self.assertEqual(with_cover[0].get("background"), "https://media.kitsu.app/cover.jpg")

        # ...but is kept as a last resort instead of leaving the card without a backdrop
        lone = [item()]
        enrich_catalog_metas_artwork(lone, user={"meta_backdrop_provider": "tvdb"})
        self.assertEqual(lone[0].get("background"), banner)

    def test_map_kitsu_to_stremio_backdrop_provider_tvdb(self):
        kitsu_data = {
            "data": {
                "id": "5555",
                "attributes": {
                    "canonicalTitle": "Backdrop Test",
                    "subtype": "tv",
                    "episodeCount": 1,
                    "coverImage": {"original": "https://kitsu/cover.jpg"},
                },
            },
            "included": [],
        }
        anizp_data = {
            "images": [{"coverType": "Fanart", "url": "https://tvdb/fanart.jpg"}],
        }
        cinemeta_data = {
            "background": "https://metahub/cin.jpg",
        }

        # TVDB pref picks TVDB fanart
        m_tvdb = map_kitsu_to_stremio(
            kitsu_data, "kitsu:5555", anizp_data=anizp_data, cinemeta_data=cinemeta_data, backdrop_provider="tvdb"
        )
        self.assertEqual(m_tvdb["background"], "https://tvdb/fanart.jpg")

        # Cinemeta pref picks Cinemeta
        m_cinemeta = map_kitsu_to_stremio(
            kitsu_data, "kitsu:5555", anizp_data=anizp_data, cinemeta_data=cinemeta_data, backdrop_provider="cinemeta"
        )
        self.assertEqual(m_cinemeta["background"], "https://metahub/cin.jpg")

        # Legacy Fanart pref also picks Cinemeta via normalization
        m_fanart = map_kitsu_to_stremio(
            kitsu_data, "kitsu:5555", anizp_data=anizp_data, cinemeta_data=cinemeta_data, backdrop_provider="fanart"
        )
        self.assertEqual(m_fanart["background"], "https://metahub/cin.jpg")

        # Kitsu pref picks Kitsu cover
        m_kitsu = map_kitsu_to_stremio(
            kitsu_data, "kitsu:5555", anizp_data=anizp_data, cinemeta_data=cinemeta_data, backdrop_provider="kitsu"
        )
        self.assertEqual(m_kitsu["background"], "https://kitsu/cover.jpg")

    def test_normalize_backdrop_pref(self):
        from app.lib.meta_providers import normalize_backdrop_pref
        self.assertEqual(normalize_backdrop_pref("cinemeta"), "cinemeta")
        self.assertEqual(normalize_backdrop_pref("fanart"), "cinemeta")
        self.assertEqual(normalize_backdrop_pref("anilist"), "tvdb")
        self.assertEqual(normalize_backdrop_pref("tvdb"), "tvdb")
        self.assertEqual(normalize_backdrop_pref("kitsu"), "kitsu")
        self.assertEqual(normalize_backdrop_pref("fanarttv"), "fanarttv")
        self.assertEqual(normalize_backdrop_pref(""), "cinemeta")
        self.assertEqual(normalize_backdrop_pref(None), "cinemeta")
        self.assertEqual(normalize_backdrop_pref("unknown_provider"), "cinemeta")


class TestMovieImdbIdField(unittest.TestCase):
    def test_movie_includes_valid_imdb_id_and_series_never_does(self):
        movie_kitsu = {
            "data": {
                "id": "45597",
                "type": "anime",
                "attributes": {"canonicalTitle": "Suzume", "subtype": "movie", "episodeCount": 1},
            }
        }
        series_kitsu = {
            "data": {
                "id": "269",
                "type": "anime",
                "attributes": {"canonicalTitle": "Bleach", "subtype": "tv", "episodeCount": 366},
            }
        }
        anizp = {"mappings": {"imdb_id": "tt16428256"}}
        movie_meta = map_kitsu_to_stremio(movie_kitsu, "kitsu:45597", anizp_data=anizp)
        self.assertEqual(movie_meta["type"], "movie")
        self.assertEqual(movie_meta.get("imdb_id"), "tt16428256")

        series_meta = map_kitsu_to_stremio(series_kitsu, "kitsu:269", anizp_data={"mappings": {"imdb_id": "tt0434665"}})
        self.assertEqual(series_meta["type"], "series")
        self.assertNotIn("imdb_id", series_meta)

        bad_imdb_meta = map_kitsu_to_stremio(movie_kitsu, "kitsu:45597", anizp_data={"mappings": {"imdb_id": "bad123"}})
        self.assertNotIn("imdb_id", bad_imdb_meta)
