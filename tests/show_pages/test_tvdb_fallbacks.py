import tests  # noqa: F401  isort: skip

import unittest

from app.lib.anilist_covers import is_expiring_url, stable_image
from app.routes.catalog.formatting import _replace_expiring_poster
from app.services.tvdb_title_fallback import _season_episode_count, plan_offset

SIGNED = (
    "https://kitsu-production-media.s3.us-west-002.backblazeb2.com/anime/50823/poster_image/x.jpg"
    "?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Date=20261213T144658Z&X-Amz-Expires=900&X-Amz-Signature=ab"
)
STABLE = "https://media.kitsu.app/anime/poster_images/1/original.jpg"
AL = "https://s4.anilist.co/file/anilistcdn/media/anime/cover/large/bx213657-a.jpg"


class StableImageTests(unittest.TestCase):
    def test_detects_signed_links(self):
        self.assertTrue(is_expiring_url(SIGNED))
        self.assertFalse(is_expiring_url(STABLE))
        self.assertFalse(is_expiring_url(None))

    def test_skips_signed_sizes(self):
        self.assertEqual(stable_image({"original": SIGNED, "large": STABLE}, "original", "large"), STABLE)
        self.assertEqual(stable_image({"original": SIGNED}, "original", "large"), "")
        self.assertEqual(stable_image(SIGNED), "")
        self.assertEqual(stable_image(None), "")


class ReplaceExpiringPosterTests(unittest.TestCase):
    def test_plain_poster_swapped_for_anilist(self):
        meta = {"poster": SIGNED, "anilist_id": "213657"}
        _replace_expiring_poster(meta, lambda _aid: AL)
        self.assertEqual(meta["poster"], AL)

    def test_badge_url_keeps_badge_but_swaps_source(self):
        meta = {"poster": "https://beta.example/1/poster/x.jpg?url=" + SIGNED.replace("&", "%26").replace("?", "%3F")
                + "&badge=new", "poster_mal": "https://cdn.myanimelist.net/images/anime/1/1l.jpg"}
        _replace_expiring_poster(meta, lambda _aid: "")
        self.assertIn("badge=new", meta["poster"])
        self.assertIn("myanimelist", meta["poster"])
        self.assertNotIn("X-Amz", meta["poster"])

    def test_stable_poster_untouched(self):
        meta = {"poster": STABLE, "anilist_id": "1"}
        _replace_expiring_poster(meta, lambda _aid: AL)
        self.assertEqual(meta["poster"], STABLE)

    def test_dead_link_cleared_when_nothing_else(self):
        meta = {"poster": SIGNED}
        _replace_expiring_poster(meta, lambda _aid: "")
        self.assertEqual(meta["poster"], "")


class TvdbTitlePlanTests(unittest.TestCase):
    def test_second_cour_offset(self):
        own = {"start": "2026-10-11", "episodes": 12}
        siblings = [{"start": "2026-04-12", "episodes": 12, "subtype": "TV"}]
        self.assertEqual(plan_offset(own, siblings, 24), 12)

    def test_first_cour_ignores_later_parts(self):
        own = {"start": "2026-04-12", "episodes": 12}
        siblings = [{"start": "2026-10-11", "episodes": 12, "subtype": "TV"}]
        self.assertEqual(plan_offset(own, siblings, 24), 0)

    def test_refuses_when_counts_overflow_season(self):
        own = {"start": "2026-10-11", "episodes": 13}
        siblings = [{"start": "2026-04-12", "episodes": 12, "subtype": "TV"}]
        self.assertIsNone(plan_offset(own, siblings, 24))

    def test_refuses_unknown_sibling_count_or_odd_subtype(self):
        own = {"start": "2026-10-11", "episodes": 12}
        self.assertIsNone(plan_offset(own, [{"start": "2026-04-12", "episodes": None, "subtype": "TV"}], 24))
        self.assertIsNone(plan_offset(own, [{"start": "2026-04-12", "episodes": 1, "subtype": "movie"}], 24))
        self.assertIsNone(plan_offset(own, [{"start": None, "episodes": 12, "subtype": "TV"}], 24))

    def test_counts_only_regular_episodes_of_season(self):
        eps = [{"seasonNumber": "2", "number": str(n)} for n in range(1, 25)]
        eps += [{"seasonNumber": "1", "number": "1"}, {"seasonNumber": "2", "number": "0"}]
        self.assertEqual(_season_episode_count(eps, 2), 24)


class TestEpisodeStills(unittest.TestCase):
    def test_tvdb_still_used_for_tvdb_id_match_not_season_guess(self):
        from app.routes.meta import stremio as stremio_meta

        tvdb_ep = {"id": 9001, "seasonNumber": 1, "number": 1, "image": "https://artworks.thetvdb.com/still.jpg"}
        by_id = {9001: tvdb_ep}
        by_se = {(1, 1): tvdb_ep}

        ep_id, by_id_flag = stremio_meta._match_tvdb_episode_with_source(
            {"tvdbId": 9001, "episodeNumber": 1},
            1,
            1,
            False,
            by_id,
            by_se,
            {},
            allow_season_one_fallback=True,
            episode_airdate=None,
        )
        self.assertEqual(ep_id, tvdb_ep)
        self.assertTrue(by_id_flag)

        ep_guess, guess_flag = stremio_meta._match_tvdb_episode_with_source(
            {"episodeNumber": 1},
            1,
            1,
            False,
            by_id,
            by_se,
            {},
            allow_season_one_fallback=True,
            episode_airdate=None,
        )
        self.assertEqual(ep_guess, tvdb_ep)
        self.assertFalse(guess_flag)

        # Existing _match_tvdb_episode still returns dict | None.
        self.assertIs(
            stremio_meta._match_tvdb_episode(
                {"tvdbId": 9001}, 1, 1, False, by_id, by_se, {},
                allow_season_one_fallback=True, episode_airdate=None,
            ),
            tvdb_ep,
        )

        # Verify actual video mapping in map_kitsu_to_stremio uses still for tvdbId match and skips it for guess.
        kitsu_data = {
            "data": {
                "id": "10",
                "attributes": {
                    "canonicalTitle": "Test Show",
                    "subtype": "TV",
                    "status": "finished",
                    "episodeCount": 1,
                    "startDate": "2024-01-01",
                },
            },
            "included": [
                {"type": "episodes", "id": "ep1", "attributes": {"number": 1, "canonicalTitle": "Ep 1", "airdate": "2024-01-01"}},
            ],
        }
        meta_by_id = stremio_meta.map_kitsu_to_stremio(
            kitsu_data,
            "kitsu:10",
            anizp_data={"episodes": {"1": {"tvdbId": 9001, "episodeNumber": 1}}},
            tvdb_episodes=[tvdb_ep],
            episodes_provider="anizp",
        )
        self.assertEqual(meta_by_id["videos"][0]["thumbnail"], "https://artworks.thetvdb.com/still.jpg")

        meta_by_guess = stremio_meta.map_kitsu_to_stremio(
            kitsu_data,
            "kitsu:10",
            anizp_data={"episodes": {"1": {"episodeNumber": 1}}},
            tvdb_episodes=[tvdb_ep],
            episodes_provider="anizp",
        )
        self.assertNotEqual(meta_by_guess["videos"][0]["thumbnail"], "https://artworks.thetvdb.com/still.jpg")
