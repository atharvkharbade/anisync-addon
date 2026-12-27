import tests  # noqa: F401  isort: skip

import datetime as dt
import re
import subprocess
import unittest
from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import mongomock

from app.api import anilist as anilist_api
from app.factory import create_app
from app.routes.catalog import custom as custom_catalog
from app.routes.ui import config_form


class TestAnilistDateRanges(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.app = create_app()
        self.db = mongomock.MongoClient().db

    def test_validation_rules_and_cache_key_stability(self):
        # 1. Valid boundaries 1..365
        self.assertEqual(
            custom_catalog.canonicalize_custom_params("anilist_search", {"startedLastDays": 1}),
            {"sort": "POPULARITY_DESC", "startedLastDays": 1},
        )
        self.assertEqual(
            custom_catalog.canonicalize_custom_params("anilist_search", {"startingNextDays": 365}),
            {"sort": "POPULARITY_DESC", "startingNextDays": 365},
        )

        # 2. Out-of-range and non-int rejected
        for bad in (0, -5, 366, "abc", 1.5):
            with self.assertRaises(ValueError):
                custom_catalog.canonicalize_custom_params("anilist_search", {"startedLastDays": bad})
            with self.assertRaises(ValueError):
                custom_catalog.canonicalize_custom_params("anilist_search", {"startingNextDays": bad})

        # 3. Cannot set both ranges at once
        with self.assertRaises(ValueError):
            custom_catalog.canonicalize_custom_params(
                "anilist_search", {"startedLastDays": 7, "startingNextDays": 7}
            )

        # 4. Cannot combine range with season/seasonYear/yearFrom/yearTo
        for range_key in ("startedLastDays", "startingNextDays"):
            for conflict in (
                {"season": "WINTER"},
                {"seasonYear": 2026},
                {"yearFrom": 2025},
                {"yearTo": 2026},
            ):
                with self.assertRaises(ValueError) as ctx:
                    custom_catalog.canonicalize_custom_params(
                        "anilist_search", {range_key: 14, **conflict}
                    )
                self.assertEqual(str(ctx.exception), "Use either a date range or a season/year, not both.")

        # 5. Cache key changes with UTC date for range, stays identical for fixed-params catalog
        day1 = date(2026, 11, 30)
        day2 = date(2026, 12, 1)
        self.assertNotEqual(
            custom_catalog.custom_catalog_cache_key("anilist_search", {"startedLastDays": 7}, utc_date=day1),
            custom_catalog.custom_catalog_cache_key("anilist_search", {"startedLastDays": 7}, utc_date=day2),
        )
        legacy_key_d1 = custom_catalog.custom_catalog_cache_key("anilist_search", {"genres": ["Action"], "yearFrom": 2020}, utc_date=day1)
        legacy_key_d2 = custom_catalog.custom_catalog_cache_key("anilist_search", {"genres": ["Action"], "yearFrom": 2020}, utc_date=day2)
        self.assertEqual(legacy_key_d1, legacy_key_d2)

    async def test_computed_windows_edges_and_day_shift(self):
        captured = []

        async def _fake_gql(_token, _query, variables=None):
            captured.append(dict(variables or {}))
            return {"data": {"Page": {"pageInfo": {"hasNextPage": False}, "media": []}}}

        with patch.object(anilist_api, "_gql", AsyncMock(side_effect=_fake_gql)):
            # startedLastDays=7 on 2026-03-02 -> window [2026-02-24, 2026-03-02] -> exclusive (20260223, 20260303)
            await anilist_api.search_anime_filtered({"startedLastDays": 7}, as_of_date=date(2026, 3, 2))
            self.assertEqual(captured[-1]["startDateGreater"], 20260223)
            self.assertEqual(captured[-1]["startDateLesser"], 20260303)

            # startedLastDays=1 on 2026-11-30 -> today only [2026-11-30, 2026-11-30] -> exclusive (20261129, 20261201)
            await anilist_api.search_anime_filtered({"startedLastDays": 1}, as_of_date=date(2026, 11, 30))
            self.assertEqual(captured[-1]["startDateGreater"], 20261129)
            self.assertEqual(captured[-1]["startDateLesser"], 20261201)

            # startingNextDays=10 on 2026-11-30 -> window [2026-12-01, 2026-12-10] -> exclusive (20261130, 20261211)
            await anilist_api.search_anime_filtered({"startingNextDays": 10}, as_of_date=date(2026, 11, 30))
            self.assertEqual(captured[-1]["startDateGreater"], 20261130)
            self.assertEqual(captured[-1]["startDateLesser"], 20261211)

            # Window moves next day
            await anilist_api.search_anime_filtered({"startingNextDays": 10}, as_of_date=date(2026, 12, 1))
            self.assertEqual(captured[-1]["startDateGreater"], 20261201)
            self.assertEqual(captured[-1]["startDateLesser"], 20261212)

            # Existing search params without relative range stay unaffected
            await anilist_api.search_anime_filtered({"yearFrom": 2020, "yearTo": 2022}, as_of_date=date(2026, 12, 1))
            self.assertEqual(captured[-1]["startDateGreater"], 20200000)
            self.assertEqual(captured[-1]["startDateLesser"], 20221232)

    async def test_midnight_cache_header_cap_and_utc_day_isolation(self):
        sample_media = [
            {
                "id": 901,
                "idMal": 901,
                "episodes": 12,
                "format": "TV",
                "description": "New show",
                "genres": ["Action"],
                "tags": [],
                "isAdult": False,
                "status": "RELEASING",
                "averageScore": 80,
                "startDate": {"year": 2026, "month": 11, "day": 29},
                "seasonYear": 2026,
                "title": {"english": "Recent Anime", "romaji": "Recent Anime"},
                "coverImage": {"large": "https://cdn.anilist.co/901.jpg"},
            }
        ]
        user = {
            "uid": "user_9",
            "manifest_token": "tok_dates",
            "hide_nsfw": True,
            "custom_catalogs": [
                {"id": "anisync_custom_99999999", "kind": "anilist_search", "name": "Recent", "params": {"startedLastDays": 7}},
            ],
        }
        gql_vars = []

        async def _fake_gql(_token, _query, variables=None):
            gql_vars.append(dict(variables or {}))
            return {"data": {"Page": {"pageInfo": {"hasNextPage": False}, "media": sample_media}}}

        clock = {"now": datetime(2026, 11, 30, 23, 55, 0, tzinfo=UTC)}

        class _FrozenDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                dt = clock["now"]
                return dt if tz is not None else dt.replace(tzinfo=None)

        with (
            patch.object(custom_catalog, "db", self.db),
            patch.object(anilist_api, "_gql", AsyncMock(side_effect=_fake_gql)),
            patch("app.routes.catalog.custom._anilist_media_to_metas", AsyncMock(return_value=[{"id": "kitsu:1", "type": "series", "name": "Recent Anime", "poster": "https://cdn.anilist.co/901.jpg"}])),
            patch("app.routes.catalog.custom.format_catalog_metas_async", AsyncMock(side_effect=lambda metas, *_a: metas)),
            patch("app.routes.catalog.resolve_install", side_effect=lambda _u: SimpleNamespace(user=user, legacy=False, notice_only=False, has_notice=False)),
            patch("app.routes.catalog.get_user", side_effect=lambda _u: user),
            patch("app.routes.catalog.custom.datetime.datetime", _FrozenDatetime),
        ):
            tc = self.app.test_client()

            # 5 minutes before UTC midnight -> max-age + stale-while-revalidate <= 300s
            resp_late = await tc.get("/tok_dates/catalog/anime/anisync_custom_99999999.json")
            self.assertEqual(resp_late.status_code, 200)
            cc = resp_late.headers["Cache-Control"]
            max_age = int(re.search(r"max-age=(\d+)", cc).group(1))
            swr_match = re.search(r"stale-while-revalidate=(\d+)", cc)
            swr = int(swr_match.group(1)) if swr_match else 0
            self.assertLessEqual(max_age + swr, 300)
            self.assertEqual(len(gql_vars), 1)
            self.assertEqual(gql_vars[0]["startDateGreater"], 20261123)
            self.assertEqual(gql_vars[0]["startDateLesser"], 20261201)

            # Warm cache hit on same UTC day does not re-query AniList
            await tc.get("/tok_dates/catalog/anime/anisync_custom_99999999.json")
            self.assertEqual(len(gql_vars), 1)

            # Next UTC day -> new cache key misses old day's cache and queries new window
            clock["now"] = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)
            resp_next = await tc.get("/tok_dates/catalog/anime/anisync_custom_99999999.json")
            self.assertEqual(resp_next.status_code, 200)
            self.assertEqual(resp_next.headers["Cache-Control"], "public, max-age=300, stale-while-revalidate=600")
            self.assertEqual(len(gql_vars), 2)
            self.assertEqual(gql_vars[1]["startDateGreater"], 20261124)
            self.assertEqual(gql_vars[1]["startDateLesser"], 20261202)

    async def test_ui_template_and_js_date_range_switching(self):
        # Verify exact modal markup copy
        user = {
            "uid": "user_9",
            "manifest_token": "tok_dates",
            "mal_enabled": False,
            "anilist_enabled": False,
            "simkl_enabled": False,
            "kitsu_enabled": False,
            "last_profile_sync": datetime.now(UTC).replace(tzinfo=None),
        }
        with (
            patch("app.services.db.users.users_collection.find_one", return_value=user),
            patch("app.routes.auth.access.owns_account", return_value=True),
            patch("app.routes.ui.routes.owns_account", return_value=True),
            patch("app.routes.ui.routes.grants", return_value=Mock(find_one=Mock(return_value=None))),
            patch("app.routes.ui.routes.session", {"user": {"uid": "user_9"}}),
        ):
            tc = self.app.test_client()
            page = await tc.get("/tok_dates/configure")
            html = await page.get_data(as_text=True)
            for expected in ("Date range", "Any time", "Started in the last…", "Starting in the next…", ">days</label>"):
                self.assertIn(expected, html)

        # Verify custom-catalogs.js omits season/year when range chosen and sends them back when switched to Any time
        node_check = subprocess.run(
            ["which", "node"],
            capture_output=True,
            text=True,
        )
        if node_check.returncode == 0:
            script = r"""
const fs = require('fs');
const src = fs.readFileSync('app/static/js/configure/custom-catalogs.js', 'utf8');
const fakeEls = {};
const makeEl = (id, init={}) => ({
  id, value: '', hidden: false, disabled: false, dataset: {}, classList: {contains: () => true},
  selectedOptions: [], listeners: {},
  addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); },
  dispatchEvent(ev) { (this.listeners[ev.type || ev] || []).forEach(fn => fn(ev)); },
  querySelectorAll() { return []; },
  replaceChildren() {},
  setAttribute() {},
  ...init,
});
for (const id of [
  'customCatalogModal','custom_catalogs_json','drag-drop-catalog-list','add-custom-catalog-btn',
  'imported-catalog-row-actions','cc-step-1','cc-step-2','cc-back-btn','cc-kind-label','cc-name',
  'cc-error','cc-preview-box','cc-preview-msg','cc-preview-posters','cc-preview-btn','cc-add-btn',
  'cc-al-list-mode','cc-al-custom-name-wrap','cc-mdb-apikey','mdblist_api_key','cc-mdb-saved',
  'cc-mdb-remove-key','cc-mdb-key-present','cc-mdb-key-removing','cc-mdb-remove-label','cc-mdb-keep-label',
  'cc-genre-filter','cc-genre-chips','cc-tag-filter','cc-tag-chips',
  'cc-al-sort','cc-al-status','cc-al-season','cc-al-season-year','cc-al-year-from','cc-al-year-to',
  'cc-al-min-score','cc-al-format','cc-al-date-range','cc-al-range-days-wrap','cc-al-range-days'
]) fakeEls[id] = makeEl(id);
const kindBtn = makeEl('kind-al', {dataset: {ccKind: 'anilist_search'}});
fakeEls.customCatalogModal.querySelectorAll = (sel) => sel === '[data-cc-kind]' ? [kindBtn] : [];
global.window = global;
global.CustomEvent = function(t){ this.type = t; };
global.document = {
  listeners: {},
  addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); },
  getElementById(id) { return fakeEls[id] || null; },
  querySelectorAll() { return []; },
  createElement() { return makeEl('tmp'); },
};
let capturedBody = null;
global.fetch = async (_url, opts) => { capturedBody = JSON.parse(opts.body); return {ok: true, json: async () => ({ok: true, count: 0, posters: []})}; };
eval(src);
document.listeners.DOMContentLoaded[0]();
kindBtn.dispatchEvent({type: 'click'});
fakeEls['cc-al-season'].value = 'SPRING';
fakeEls['cc-al-season-year'].value = '2026';
fakeEls['cc-al-year-from'].value = '2024';
fakeEls['cc-al-year-to'].value = '2026';
fakeEls['cc-al-date-range'].value = 'startedLastDays';
fakeEls['cc-al-range-days'].value = '14';
fakeEls['cc-al-date-range'].dispatchEvent({type: 'change'});
const disabledDuringRange = [
  fakeEls['cc-al-season'].disabled, fakeEls['cc-al-season-year'].disabled,
  fakeEls['cc-al-year-from'].disabled, fakeEls['cc-al-year-to'].disabled,
  fakeEls['cc-al-range-days-wrap'].hidden
];
fakeEls['cc-preview-btn'].dispatchEvent({type: 'click'});
setTimeout(() => {
  const firstParams = {...capturedBody.params};
  fakeEls['cc-al-date-range'].value = '';
  fakeEls['cc-al-date-range'].dispatchEvent({type: 'change'});
  const reenabled = [
    fakeEls['cc-al-season'].disabled, fakeEls['cc-al-range-days-wrap'].hidden
  ];
  fakeEls['cc-preview-btn'].dispatchEvent({type: 'click'});
  setTimeout(() => {
    console.log(JSON.stringify({disabledDuringRange, firstParams, reenabled, secondParams: capturedBody.params}));
  }, 10);
}, 10);
"""
            res = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
            import json

            out = json.loads(res.stdout.strip())
            self.assertEqual(out["disabledDuringRange"], [True, True, True, True, False])
            self.assertEqual(out["firstParams"].get("startedLastDays"), 14)
            for forbidden in ("season", "seasonYear", "yearFrom", "yearTo"):
                self.assertNotIn(forbidden, out["firstParams"])
            self.assertEqual(out["reenabled"], [False, True])
            self.assertEqual(out["secondParams"].get("season"), "SPRING")
            self.assertEqual(out["secondParams"].get("seasonYear"), 2026)
            self.assertNotIn("startedLastDays", out["secondParams"])
        # Also verify untouched helper exists
        self.assertTrue(callable(config_form.handle_configure_form))


class RegionAndDateRangeTest(unittest.IsolatedAsyncioTestCase):
    def test_region_normalizer_accepts_non_strings(self):
        from app.services.tmdb import normalize_content_region

        self.assertEqual(normalize_content_region({"x": 1}), "US")
        self.assertEqual(normalize_content_region(["JP"]), "US")
        self.assertEqual(normalize_content_region(" jp "), "JP")

    async def test_preview_with_object_region_is_not_a_500(self):
        from app.routes.catalog.custom import preview_custom_catalog

        payload = {"kind": "tmdb_streaming", "params": {"provider_id": 8, "media": "series"}, "content_region": {"bad": 1}}
        with patch("app.routes.catalog.custom.has_tmdb_credentials", return_value=False):
            body, status = await preview_custom_catalog({"uid": "u1"}, payload)
        self.assertIn(status, (200, 400))

    def test_blank_days_with_a_selected_range_is_rejected(self):
        from app.routes.catalog.custom import canonicalize_custom_params

        for field in ("startedLastDays", "startingNextDays"):
            with self.assertRaisesRegex(ValueError, "Enter a number of days from 1 to 365."):
                canonicalize_custom_params("anilist_search", {"sort": "POPULARITY_DESC", field: ""})
        self.assertNotIn("startedLastDays", canonicalize_custom_params("anilist_search", {"sort": "POPULARITY_DESC"}))

    async def test_request_crossing_midnight_is_not_cached(self):
        from app.routes.catalog import custom

        app = create_app()
        times = iter([
            dt.datetime(2026, 12, 1, 23, 59, 58, tzinfo=dt.UTC),
            dt.datetime(2026, 12, 2, 0, 0, 2, tzinfo=dt.UTC),
        ])

        class _DT(dt.datetime):
            @classmethod
            def now(cls, tz=None):
                return next(times, dt.datetime(2026, 12, 2, 0, 0, 3, tzinfo=dt.UTC))

        user = {
            "uid": "u1",
            "custom_catalogs": [
                {"id": "anisync_custom_a", "kind": "anilist_search", "name": "R", "params": {"sort": "POPULARITY_DESC", "startedLastDays": 7}}
            ],
        }
        metas = [{"id": "kitsu:1", "kitsu_id": "1", "name": "A"}]

        async def _passthrough(items, *a, **k):
            return items

        with (
            patch.object(custom.datetime, "datetime", _DT),
            patch.object(custom, "fetch_custom_catalog_items", AsyncMock(return_value=(metas, 1, 1))),
            patch.object(custom, "apply_catalog_dub_filter", side_effect=_passthrough),
            patch.object(custom, "apply_content_filters", side_effect=_passthrough),
            patch.object(custom, "format_catalog_metas_async", side_effect=_passthrough, create=True),
        ):
            async with app.test_request_context("/x"):
                resp = await custom.handle_custom_catalog(user, "u1", "anime", "anisync_custom_a", {})
        self.assertIn("no-store", resp.headers["Cache-Control"])
