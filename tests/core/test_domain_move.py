import tests  # noqa: F401  isort: skip

import unittest
from unittest.mock import patch

from quart import Quart, request

from app.factory import create_app
from app.routes import install_access
from app.routes.domain import redirect_legacy_browser
from app.routes.install_access import (
    DOMAIN_NOTICE_ID,
    NOTICE_ID,
    InstallAccess,
    add_notices,
    is_notice_id,
    notice_meta,
    notice_metas,
    on_old_domain,
)
from config import Config


class DomainMove(unittest.IsolatedAsyncioTestCase):
    async def test_classification_and_redirects(self):
        app = create_app()
        with patch.multiple(Config, PROTOCOL="https", REDIRECT_URL="anisync.moe", ADDON_LEGACY_HOSTS=("old.example",)):
            client = app.test_client()
            old = {"Host": "old.example:443"}
            async with app.test_request_context("/some-token/configure?next=%2Fhome", headers=old):
                request.scope["raw_path"] = b"/some%2Dtoken/configure"
                response = await redirect_legacy_browser()
                self.assertEqual(response.status_code, 308)
                self.assertEqual(response.headers["Location"], "https://anisync.moe/some%2Dtoken/configure?next=%2Fhome")
            for path in ("/manifest.json", "/catalog/anime/default.json", "/meta/anime/default.json", "/logo.png"):
                response = await client.get(path, headers=old)
                self.assertEqual(response.status_code, 200, path)
            response = await client.post("/configure", headers=old, form={"manifest_token": "secret"})
            self.assertEqual(response.status_code, 400)
            self.assertNotIn("Location", response.headers)
            self.assertEqual((await client.head("/privacy.json", headers=old)).status_code, 308)
            self.assertEqual((await client.get("/privacy", headers={"Host": "local.example"})).status_code, 200)

    async def test_legacy_callback_restarts_without_forwarding_code(self):
        with patch.multiple(Config, PROTOCOL="https", REDIRECT_URL="anisync.moe", ADDON_LEGACY_HOSTS=("old.example",)):
            client = create_app().test_client()
            for method, path in (
                ("GET", "/callback"), ("GET", "/simkl-callback"), ("GET", "/anilist-callback"), ("POST", "/anilist-save"),
            ):
                response = await client.open(path + "?code=secret", method=method, headers={"Host": "old.example"})
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.headers["Cache-Control"], "no-store")
                self.assertNotIn("Location", response.headers)
                self.assertNotIn("secret", await response.get_data(as_text=True))


USER = {"uid": "u1", "manifest_token": "tok"}
MANIFEST = {"description": "Anime", "catalogs": [{"type": "anime", "id": "comb_watching", "name": "Watching"}],
            "resources": ["catalog", "meta"], "idPrefixes": ["kitsu"]}


class TestOldDomainDetection(unittest.IsolatedAsyncioTestCase):
    async def test_host_matches_old_domains_only(self):
        app = Quart(__name__)
        with patch.object(install_access.Config, "ADDON_LEGACY_HOSTS", ("old.example.org",)):
            async with app.test_request_context("/", headers={"Host": "Old.Example.ORG:443"}):
                self.assertTrue(on_old_domain())
            async with app.test_request_context("/", headers={"Host": "anisync.moe"}):
                self.assertFalse(on_old_domain())
        self.assertFalse(on_old_domain())  # no request


class TestNotices(unittest.TestCase):
    def test_which_notices_show(self):
        self.assertEqual(notice_metas(InstallAccess(USER)), [])
        self.assertEqual([m["id"] for m in notice_metas(InstallAccess(USER, old_domain=True))], [DOMAIN_NOTICE_ID])
        self.assertEqual([m["id"] for m in notice_metas(InstallAccess(USER, legacy=True))], [NOTICE_ID])
        both = InstallAccess(USER, legacy=True, old_domain=True)
        self.assertEqual([m["id"] for m in notice_metas(both)], [NOTICE_ID, DOMAIN_NOTICE_ID])

    def test_notice_ids_open_in_old_installs(self):
        # Old manifests only route kitsu/mal/anilist/simkl IDs to AniSync.
        for meta_id in (NOTICE_ID, DOMAIN_NOTICE_ID):
            self.assertTrue(meta_id.startswith("kitsu"))
            self.assertTrue(is_notice_id(meta_id))
        self.assertFalse(is_notice_id("kitsu:12"))

    def test_meta_text_and_button(self):
        meta = notice_meta(InstallAccess(USER, old_domain=True), DOMAIN_NOTICE_ID)
        self.assertIn("disappears as soon as you install from", meta["description"])
        self.assertEqual(meta["links"][0]["name"], "Configure AniSync")
        self.assertTrue(meta["poster"].split("?")[0].endswith("/assets/domain_poster.jpg"))
        self.assertTrue(meta["background"].split("?")[0].endswith("/assets/domain_landscape.jpg"))
        old = notice_meta(InstallAccess(USER, legacy=True), "anisync:notice:reinstall")
        self.assertEqual(old["id"], "anisync:notice:reinstall")
        self.assertIn("disappears as soon as you reinstall", old["description"])
        self.assertIsNone(notice_meta(InstallAccess(USER), DOMAIN_NOTICE_ID))

    def test_manifest_has_no_extra_row_unless_cut_off(self):
        self.assertIs(add_notices(MANIFEST, InstallAccess(USER)), MANIFEST)
        moved = add_notices(MANIFEST, InstallAccess(USER, old_domain=True))
        self.assertEqual([c["id"] for c in moved["catalogs"]], ["comb_watching"])
        self.assertTrue(moved["description"].startswith("AniSync 2.0 is here"))
        both = add_notices(MANIFEST, InstallAccess(USER, legacy=True, old_domain=True))
        self.assertEqual([c["id"] for c in both["catalogs"]], ["comb_watching"])
        cut = add_notices(MANIFEST, InstallAccess(USER, legacy=True, notice_only=True))
        self.assertEqual([c["id"] for c in cut["catalogs"]], ["anisync_reinstall"])
        self.assertTrue(any(NOTICE_ID.startswith(p) for p in cut["idPrefixes"]))


class TestRowsGetNotice(unittest.IsolatedAsyncioTestCase):
    TOP_ROWS = {"comb_watching": False, "anisync_item_1": True}
    DUE = True

    async def _get(self, access, path):
        from app.routes.utils import respond_with
        from run import app

        async def fake_catalog(*args, **kwargs):
            return await respond_with({"metas": [{"id": "kitsu:1", "type": "anime", "name": "Show"}]})

        with (
            patch("app.routes.catalog.resolve_install", return_value=access),
            patch("app.routes.catalog._user_catalog", side_effect=fake_catalog),
            patch("app.routes.catalog._notice_rows", return_value=self.TOP_ROWS),
            patch("app.routes.catalog.domain_notice_due", return_value=self.DUE),
        ):
            response = await app.test_client().get(path)
            return response, await response.get_json()

    async def test_only_first_page_of_top_row(self):
        access = InstallAccess(USER, old_domain=True)
        response, body = await self._get(access, "/tok/catalog/anime/comb_watching.json")
        self.assertEqual([m["id"] for m in body["metas"]], [DOMAIN_NOTICE_ID, "kitsu:1"])
        self.assertEqual(body["metas"][0]["posterShape"], "poster")
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        _, later = await self._get(access, "/tok/catalog/anime/comb_watching/skip=20.json")
        self.assertEqual([m["id"] for m in later["metas"]], ["kitsu:1"])
        _, third = await self._get(access, "/tok/catalog/anime/comb_completed.json")
        self.assertEqual([m["id"] for m in third["metas"]], ["kitsu:1"])

    async def test_landscape_row_gets_wide_poster(self):
        _, body = await self._get(InstallAccess(USER, old_domain=True), "/tok/catalog/anime/anisync_item_1.json")
        self.assertEqual(body["metas"][0]["posterShape"], "landscape")
        self.assertIn("/assets/domain_landscape.jpg", body["metas"][0]["poster"])

    async def test_new_domain_rows_unchanged(self):
        _, body = await self._get(InstallAccess(USER), "/tok/catalog/anime/comb_watching.json")
        self.assertEqual([m["id"] for m in body["metas"]], ["kitsu:1"])

    async def test_cut_off_link_shows_notice_in_any_row(self):
        access = InstallAccess(USER, legacy=True, notice_only=True)
        _, body = await self._get(access, "/tok/catalog/anime/comb_completed.json")
        self.assertEqual([m["id"] for m in body["metas"]], [NOTICE_ID])

    async def test_domain_poster_stops_after_its_opens(self):
        self.DUE = False
        _, body = await self._get(InstallAccess(USER, old_domain=True), "/tok/catalog/anime/comb_watching.json")
        self.assertEqual([m["id"] for m in body["metas"]], ["kitsu:1"])
        # The reinstall notice for an old link is not limited.
        both = InstallAccess(USER, legacy=True, old_domain=True)
        _, body = await self._get(both, "/tok/catalog/anime/comb_watching.json")
        self.assertEqual([m["id"] for m in body["metas"]], [NOTICE_ID, "kitsu:1"])


class TestTopRows(unittest.TestCase):
    def test_skips_search_and_required_extras(self):
        from app.routes import catalog

        catalogs = [
            {"id": "anisync_search", "extra": [{"name": "search", "isRequired": True}]},
            {"id": "anisync_genre", "extra": [{"name": "genre", "isRequired": True}]},
            {"id": "comb_watching", "posterShape": "poster"},
            {"id": "comb_completed", "posterShape": "poster"},
        ]
        catalog._NOTICE_ROWS.clear()
        with patch("app.routes.manifest.catalogs.filter_user_catalogs", return_value=catalogs):
            self.assertEqual(catalog._notice_rows({"uid": "x1"}), {"comb_watching": False})

    def test_skips_rows_old_installs_lack(self):
        from app.routes import catalog

        catalogs = [
            {"id": "anilist_favourites", "posterShape": "poster"},
            {"id": "kitsu_favourites", "posterShape": "poster"},
            {"id": "anisync_item_1", "posterShape": "landscape"},
            {"id": "anisync_trending", "posterShape": "landscape"},
            {"id": "comb_watching", "posterShape": "poster"},
        ]
        catalog._NOTICE_ROWS.clear()
        with patch("app.routes.manifest.catalogs.filter_user_catalogs", return_value=catalogs):
            self.assertEqual(catalog._notice_rows({"uid": "x2"}), {"anisync_trending": True})


class TestCutoffDateInText(unittest.TestCase):
    def test_reinstall_notice_names_the_date(self):
        from datetime import date

        from app.lib.notices import stop_working_when
        from config import Config

        self.assertEqual(stop_working_when(None), "soon")
        self.assertEqual(stop_working_when(date(2027, 1, 30)), "on 30 January 2027")
        with patch.object(Config, "LEGACY_UID_CUTOFF", date(2027, 1, 30)):
            meta = install_access.reinstall_meta(notice_only=False)
            self.assertIn("will stop working on 30 January 2027.", meta["description"])
            manifest = add_notices(MANIFEST, InstallAccess(USER, legacy=True))
            self.assertIn("will stop working on 30 January 2027.", manifest["description"])
        with patch.object(Config, "LEGACY_UID_CUTOFF", None):
            self.assertIn("will stop working soon.", install_access.reinstall_meta(notice_only=False)["description"])


class TestDomainNoticeViews(unittest.TestCase):
    def setUp(self):
        import mongomock

        self.db = mongomock.MongoClient().db
        self.patcher = patch.object(install_access, "db", self.db)
        self.patcher.start()

    def tearDown(self):
        self.patcher.stop()

    def test_shows_for_ten_opens(self):
        from datetime import UTC, datetime, timedelta

        start = datetime(2026, 12, 20, tzinfo=UTC)
        for i in range(install_access.DOMAIN_NOTICE_OPENS):
            now = start + timedelta(hours=i)
            self.assertTrue(install_access.domain_notice_due("u1", now))
            # More requests in the same visit don't use up an open.
            self.assertTrue(install_access.domain_notice_due("u1", now + timedelta(minutes=5)))
        self.assertFalse(install_access.domain_notice_due("u1", start + timedelta(days=2)))
        self.assertEqual(self.db.domain_notice_views.find_one({"_id": "u1"})["opens"], install_access.DOMAIN_NOTICE_OPENS)
        # Other accounts have their own count.
        self.assertTrue(install_access.domain_notice_due("u2", start + timedelta(days=2)))

    def test_database_error_still_shows(self):
        with patch.object(install_access, "db", None):
            self.assertTrue(install_access.domain_notice_due("u1"))
