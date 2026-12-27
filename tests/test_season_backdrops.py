import tests  # noqa: F401  isort: skip

import unittest
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlencode, urlsplit

from pymongo.errors import DuplicateKeyError

from app.lib import meta_providers
from app.lib.id_resolver import fribb
from app.routes.catalog.formatting import format_catalog_metas

CATALOG = "anisync_trending"
POSTER = "https://img.example/poster.jpg"
SERIES_BACKGROUND = "https://img.example/series.jpg"
TVDB_ID = "307375"
IMDB_ID = "tt5897304"
MAL_IDS = ("32182", "37510", "50172")


def _mapping(season):
    return {
        "mal_id": MAL_IDS[season - 1],
        "kitsu_id": 100 + season,
        "imdb_id": IMDB_ID,
        "tvdb_id": TVDB_ID,
        "tvdb_season": season,
    }


def _card(season, **fields):
    return {"id": f"mal:{MAL_IDS[season - 1]}", "type": "series", "poster": POSTER, **fields}


def _thumb(url, season=2, lang="en", likes="5"):
    return {"season": str(season), "lang": lang, "likes": likes, "url": url}


class TestSeasonBackdrops(unittest.TestCase):
    def setUp(self):
        self.db = MagicMock()
        self.db.fribb_mappings.find.return_value = [_mapping(season) for season in (1, 2, 3)]
        self.db.cinemeta_meta_cache.find.return_value = [
            {"imdb_id": IMDB_ID, "data": {"background": SERIES_BACKGROUND}}
        ]
        self.db.anizp_meta_cache.find.return_value = [{"key": f"mal_{mal_id}", "data": {}} for mal_id in MAL_IDS]
        for patcher in (
            patch("app.services.db.db", self.db),
            patch("app.services.poster.get_poster_url", side_effect=lambda **kwargs: kwargs["fallback_poster"]),
            patch.object(meta_providers.Config, "FANART_API_KEY", ""),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.warm = self.enterContext(patch.object(meta_providers, "_schedule_bg"))

    def _fanart(self, **data):
        self.db.fanart_meta_cache.find.return_value = [{"kind": "tv", "ext_id": TVDB_ID, "data": data}]

    def _format(self, items, pref="cinemeta", *, shape="landscape", legacy=False, fanart_key=None):
        user = {"metadata_provider": "custom", "meta_backdrop_provider": pref, "hide_nsfw": False}
        if fanart_key:
            user["fanart_personal_key"] = fanart_key
        if legacy:
            user["catalog_shapes"] = {CATALOG: shape}
        else:
            user["catalog_configs"] = {CATALOG: {"shape": shape}}
        return format_catalog_metas(items, user, "series", CATALOG)

    def test_mob_psycho_uses_exact_season_thumbs_regardless_of_page_order(self):
        self._fanart(
            seasonthumb=[
                _thumb("https://img.example/season-1.jpg", season=1),
                _thumb("https://img.example/season-2-neutral.jpg", lang="00", likes="200"),
                _thumb("https://img.example/season-2-low.jpg", likes="1"),
                _thumb("https://img.example/season-2b.jpg"),
                _thumb(" https://img.example/season-2.jpg "),
                _thumb("https://img.example/season-3.jpg", season=3),
                _thumb(" ", likes="500"),
                None,
            ]
        )
        items = [_card(season) for season in (1, 2, 3)]
        cards = self._format(items, legacy=True)
        expected = [SERIES_BACKGROUND, "https://img.example/season-2.jpg", "https://img.example/season-3.jpg"]
        self.assertEqual([card["poster"] for card in cards], expected)
        self.assertEqual([card["landscape_poster"] for card in cards], expected)
        self.assertEqual([card["background"] for card in cards], [SERIES_BACKGROUND] * 3)
        self.db.fribb_mappings.find.assert_called_once()
        self.db.fanart_meta_cache.find.assert_called_once()
        self.assertEqual(self.db.fanart_meta_cache.find.call_args.args[0], {"$or": [{"kind": "tv", "ext_id": TVDB_ID}]})
        self.assertEqual(self._format(items[::-1])[0]["poster"], expected[2])
        self.assertEqual(self._format(items[1:2])[0]["poster"], expected[1])
        self.warm.assert_not_called()

    def test_verified_kitsu_fallback_supports_stored_catalogs_and_metadata_cache(self):
        legacy_banner = "https://media.kitsu.app/anime/cover_images/102/large.jpg"
        cached_banner = "https://img.example/kitsu-103.jpg"
        self.db.kitsu_meta_cache.find.return_value = [
            {"kitsu_id": "103", "data": {"data": {"attributes": {"coverImage": {"large": cached_banner}}}}}
        ]
        generic_cover = {"large": "https://img.example/portrait-cover.jpg"}
        items = [_card(2, background=legacy_banner), _card(3, coverImage=generic_cover)]
        cards = self._format(items)
        self.assertEqual([card["poster"] for card in cards], [legacy_banner, cached_banner])
        self.assertEqual([card["background"] for card in cards], [SERIES_BACKGROUND] * 2)
        self.warm.assert_not_called()

    def test_generic_cover_without_kitsu_provenance_does_not_override_series_art(self):
        item = _card(2, coverImage={"large": "https://img.example/portrait-only.jpg"})
        self.assertEqual(self._format([item])[0]["poster"], SERIES_BACKGROUND)

    def test_provenance_and_clean_poster_exclusion_on_badged_cards(self):
        banner = "https://img.example/kitsu-102.jpg"
        self._fanart(seasonthumb=[_thumb(POSTER)])
        badge = f"https://addon.example/user/poster/102.jpg?{urlencode({'url': POSTER, 'badge': 'new'})}"
        item = _card(2, poster=badge, background=banner, _kitsu_banner=banner)
        card = self._format([item])[0]
        self.assertEqual(card["poster"], card["landscape_poster"])
        self.assertEqual(card["portrait_poster"], badge)
        self.assertEqual(parse_qs(urlsplit(card["poster"]).query)["url"], [banner])
        self.assertEqual(parse_qs(urlsplit(card["poster"]).query)["badge"], ["new"])
        self.assertEqual(parse_qs(urlsplit(card["poster"]).query)["shape"], ["landscape"])
        self.assertEqual(parse_qs(urlsplit(card["background"]).query)["url"], [SERIES_BACKGROUND])
        self.assertNotIn("_kitsu_banner", card)

    def test_rotation_uses_preferred_ranked_distinct_images_and_never_wraps(self):
        urls = [f"https://img.example/series-{index}.jpg" for index in (1, 2, 3)]
        for pref in ("fanarttv", "tvdb"):
            with self.subTest(pref=pref):
                for count in (2, 3):
                    ranked_urls = [urls[0], urls[0], *urls[1:count]]
                    self._fanart(
                        showbackground=[
                            {"url": url, "likes": str(100 - index)} for index, url in enumerate(ranked_urls)
                        ]
                    )
                    self.db.tvdb_meta_cache.find.return_value = [
                        {
                            "kind": "tv",
                            "ext_id": TVDB_ID,
                            "data": [{"image": url, "score": 100 - index} for index, url in enumerate(ranked_urls)],
                        }
                    ]
                    cards = self._format([_card(1), _card(2), _card(3)], pref)
                    self.assertEqual([card["background"] for card in cards], [urls[0]] * 3)
                    third = urls[2] if count == 3 else urls[0]
                    self.assertEqual([card["poster"] for card in cards], [urls[0], urls[1], third])

    def test_movies_and_unknown_seasons_keep_existing_art(self):
        self._fanart(seasonthumb=[_thumb("https://img.example/sequel.jpg")])
        cards = self._format([_card(2, type="movie"), {"id": "tt5897304", "poster": POSTER}])
        self.assertEqual([card["poster"] for card in cards], [SERIES_BACKGROUND] * 2)
        self.db.fanart_meta_cache.find.assert_not_called()

    def test_portrait_rows_and_explicit_kitsu_preference_keep_existing_art(self):
        self._fanart(seasonthumb=[_thumb("https://img.example/sequel.jpg")])
        item = _card(2, coverImage={"large": "https://img.example/cover.jpg"})
        portrait = self._format([item], shape="poster")[0]
        self.assertEqual(portrait["poster"], POSTER)
        self.assertEqual(portrait["landscape_poster"], SERIES_BACKGROUND)
        self.assertEqual(self._format([item], pref="kitsu")[0]["poster"], item["coverImage"]["large"])
        self.db.fanart_meta_cache.find.assert_not_called()

    def test_conflicting_fribb_mappings_keep_existing_art(self):
        self._fanart(seasonthumb=[_thumb("https://img.example/sequel.jpg")])
        rows = [_mapping(2), {**_mapping(2), "tvdb_id": "999"}]
        self.db.fribb_mappings.find.return_value = rows
        for docs in (rows, rows[::-1]):
            self.db.fribb_mappings.find.return_value = docs
            self.assertEqual(self._format([_card(2)])[0]["poster"], SERIES_BACKGROUND)
        self.db.fanart_meta_cache.find.assert_not_called()

    def test_split_cours_share_matching_tvdb_season(self):
        artwork = "https://img.example/season-2.jpg"
        self._fanart(seasonthumb=[_thumb(artwork)])
        self.db.fribb_mappings.find.return_value = [_mapping(2), {**_mapping(3), "tvdb_season": 2}]
        self.assertEqual([card["poster"] for card in self._format([_card(2), _card(3)])], [artwork, artwork])

    def test_kitsu_banner_url_formats(self):
        ok = meta_providers._is_kitsu_banner
        self.assertTrue(ok("https://media.kitsu.app/anime/cover_images/41071/original.jpg"))
        self.assertTrue(ok("https://media.kitsu.app/anime/45338/cover_image/7b07f742.jpg"))
        self.assertFalse(ok("https://media.kitsu.app/anime/poster_images/41071/original.jpg"))
        self.assertFalse(ok("https://example.com/anime/cover_images/1/original.jpg"))

    def test_episode_one_stills_use_entry_specific_anizip_cache(self):
        still_two = "https://img.example/season-2-episode-1.jpg"
        still_three = "https://img.example/season-3-episode-1.jpg"
        self.db.anizp_meta_cache.find.return_value = [
            {"key": "al_202", "data": {"episodes": {"2": {"image": "https://img.example/ignored.jpg"}}}},
            {"key": f"mal_{MAL_IDS[1]}", "data": {"episodes": {"1": {"image": still_two}}}},
            {"key": "al_203", "data": {"episodes": {"1": {"image": still_three}}}},
            {"key": f"mal_{MAL_IDS[2]}", "data": {}},
        ]
        items = [_card(2, anilist_id="202"), _card(3, anilist_id="203")]
        cards = self._format(items)
        self.assertEqual([card["poster"] for card in cards], [still_two, still_three])
        self.assertEqual([card["background"] for card in cards], [SERIES_BACKGROUND] * 2)
        self.db.anizp_meta_cache.find.assert_called_once()
        self.assertEqual(self.db.anizp_meta_cache.find.call_args.args[1]["data.episodes.1.image"], 1)
        self.warm.assert_not_called()

    def test_episode_still_is_lower_priority_than_rotation_and_respects_clean_poster(self):
        self.db.anizp_meta_cache.find.return_value = [
            {"key": f"mal_{MAL_IDS[1]}", "data": {"episodes": {"1": {"image": POSTER}}}}
        ]
        badge = f"https://addon.example/user/poster/102.jpg?{urlencode({'url': POSTER, 'badge': 'new'})}"
        item = _card(2, poster=badge)
        card = self._format([item])[0]
        self.assertEqual(parse_qs(urlsplit(card["poster"]).query)["url"], [SERIES_BACKGROUND])

        still = "https://img.example/episode-1.jpg"
        second = "https://img.example/series-2.jpg"
        self.db.anizp_meta_cache.find.return_value[0]["data"]["episodes"]["1"]["image"] = still
        self._fanart(showbackground=[{"url": SERIES_BACKGROUND, "likes": "2"}, {"url": second, "likes": "1"}])
        self.assertEqual(self._format([_card(2)], pref="fanarttv")[0]["poster"], second)

    def test_default_backdrop_warms_at_most_ten_uncached_sequel_shows(self):
        self.db.fribb_mappings.find.return_value = [
            {"mal_id": str(index), "tvdb_id": str(100 + index), "tvdb_season": 2} for index in range(12)
        ]
        self.db.anizp_meta_cache.find.return_value = [{"key": f"mal_{index}", "data": {}} for index in range(12)]
        self.db.fanart_meta_cache.find.return_value = [{"kind": "tv", "ext_id": "100", "data": {}}]
        cards = [{"id": f"mal:{index}", "type": "series", "poster": POSTER} for index in range(12)]
        with (
            patch.object(meta_providers.Config, "FANART_API_KEY", "server"),
            patch("app.services.fanart.bg_warm_fanart", new_callable=MagicMock) as warm_fanart,
        ):
            self._format([*cards, cards[1]], fanart_key="personal")
            self.warm.assert_called_once()
            self.warm.call_args.args[0]()
            warm_fanart.assert_called_once_with([("tv", str(index), None) for index in range(101, 111)])

    def test_sequel_warming_requires_server_key_and_skips_kitsu_and_portrait(self):
        self._format([_card(2)], fanart_key="personal")
        with patch.object(meta_providers.Config, "FANART_API_KEY", "server"):
            self._format([_card(2)], pref="kitsu")
            self._format([_card(2)], shape="poster")
        self.warm.assert_not_called()

    def test_sequel_warming_merges_with_fanart_preference_in_one_batch(self):
        self.db.fribb_mappings.find.return_value = [{**_mapping(1), "tvdb_id": "7788"}, _mapping(2), _mapping(3)]
        with (
            patch.object(meta_providers.Config, "FANART_API_KEY", "server"),
            patch("app.services.fanart.bg_warm_fanart", new_callable=MagicMock) as warm_fanart,
        ):
            self._format([_card(1), _card(2), _card(3)], pref="fanarttv", fanart_key="personal")
            self.warm.assert_called_once()
            self.warm.call_args.args[0]()
            warm_fanart.assert_called_once_with([("tv", TVDB_ID, None), ("tv", "7788", "personal")])

    def test_deferred_fanart_and_tvdb_warmers_keep_their_own_batches(self):
        with (
            patch.object(meta_providers.Config, "FANART_API_KEY", "server"),
            patch("app.services.fanart.bg_warm_fanart", new_callable=MagicMock) as warm_fanart,
            patch("app.services.tvdb.bg_warm_tvdb", new_callable=MagicMock) as warm_tvdb,
        ):
            self._format([_card(2)], pref="tvdb")
            self.assertEqual(self.warm.call_count, 2)
            for scheduled in self.warm.call_args_list:
                scheduled.args[0]()
            warm_fanart.assert_called_once_with([("tv", TVDB_ID, None)])
            warm_tvdb.assert_called_once_with([("tv", TVDB_ID)])


class TestFribbSeasonRebuild(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = self.enterContext(patch.object(fribb, "db"))
        self.client = AsyncMock()

    async def test_fresh_old_schema_rebuilds_once_and_stores_only_positive_integers(self):
        meta = {"timestamp": datetime.now(UTC).replace(tzinfo=None), "schema_version": fribb._SCHEMA_VERSION - 1}
        self.db.fribb_meta.find_one.side_effect = lambda query: meta if query["key"] == "last_updated" else None
        self.db.fribb_meta.find_one_and_update.return_value = None
        self.db.fribb_meta.update_one.side_effect = lambda query, update, **kw: meta.update(update["$set"])
        seasons = [{"tvdb": 2}, {"tvdb": True}, {"tvdb": "2"}, {"tvdb": 2.5}, {"tvdb": 0}, {"tvdb": -1}, "2", {}]
        response = MagicMock()
        response.json.return_value = [{"kitsu_id": idx, "season": season} for idx, season in enumerate(seasons, 1)]
        self.client.get.return_value = response

        await fribb.ensure_fribb_mappings(self.client)
        await fribb.ensure_fribb_mappings(self.client)

        self.client.get.assert_awaited_once()
        self.assertEqual(meta["schema_version"], fribb._SCHEMA_VERSION)
        temporary = self.db.get_collection.return_value
        rows = temporary.insert_many.call_args.args[0]
        self.assertEqual({row["kitsu_id"]: row["tvdb_season"] for row in rows if "tvdb_season" in row}, {1: 2})
        temporary.rename.assert_called_once_with("fribb_mappings", dropTarget=True)

    async def test_skips_rebuild_if_another_worker_updated_after_first_check(self):
        meta = {"timestamp": datetime.now(UTC).replace(tzinfo=None), "schema_version": fribb._SCHEMA_VERSION}
        self.db.fribb_meta.find_one.side_effect = [None, None, meta]
        self.db.fribb_meta.find_one_and_update.return_value = None

        await fribb.ensure_fribb_mappings(self.client)

        self.client.get.assert_not_awaited()
        self.db.fribb_meta.delete_one.assert_called_once()

    async def test_concurrent_insert_loser_leaves_other_workers_lock_intact(self):
        self.db.fribb_meta.find_one.return_value = None
        self.db.fribb_meta.find_one_and_update.side_effect = DuplicateKeyError("lock already exists")

        await fribb.ensure_fribb_mappings(self.client)

        self.client.get.assert_not_awaited()
        self.db.fribb_meta.delete_one.assert_not_called()


if __name__ == "__main__":
    unittest.main()
