import tests  # noqa: F401  isort: skip

import ast
import unittest
from datetime import UTC, datetime
from html.parser import HTMLParser
from pathlib import Path
from unittest.mock import Mock, patch

from app.factory import create_app
from app.routes.ui.config_form import _CLEARABLE_FIELDS, POSSIBLE_CATS
from config import Config

_ROOT = Path(__file__).resolve().parents[2]
_CONNECTED_FIELDS = {
    "custom_catalogs_json",
    "discover_source",
    "mdblist_api_key",
    "ai_provider",
    "anilist_enabled",
    "anilist_sync_progress",
    "badge_style",
    "cast_source",
    "catalog_configs",
    "combine_watchlists",
    "content_region",
    "custom_background_pattern",
    "custom_landscape_pattern",
    "custom_logo_pattern",
    "custom_poster_pattern",
    "custom_thumbnail_pattern",
    "deepseek_api_key",
    "enable_ai_recommendations",
    "enable_catalogs",
    "enable_discovery_catalogs",
    "enable_dubbed_catalogs",
    "enable_new_episodes_badge",
    "enable_recommendations",
    "enable_search",
    "excluded_genres",
    "excluded_genres__present",
    "excluded_keywords",
    "excluded_keywords__present",
    "excluded_tags",
    "excluded_tags__present",
    "fanart_personal_key",
    "gemini_api_key",
    "hide_nsfw",
    "hide_unreleased_movies_catalogs",
    "hide_unreleased_movies_search",
    "hide_unreleased_series_catalogs",
    "hide_unreleased_series_search",
    "mal_enabled",
    "mal_sync_progress",
    "manifest_token",
    "meta_airing_provider",
    "meta_backdrop_provider",
    "meta_episodes_provider",
    "meta_poster_provider",
    "meta_synopsis_provider",
    "metadata_language",
    "metadata_provider",
    "poster_provider",
    "preserve_watchlist_rows",
    "rec_excluded_movie_genres",
    "rec_excluded_movie_genres__present",
    "rec_excluded_series_genres",
    "rec_excluded_series_genres__present",
    "rec_item_slots",
    "rec_theme_rows",
    "recommendations_filter_watched",
    "rpdb_api_key",
    "rpdb_in_search",
    "show_airing_in_synopsis",
    "show_filler_tags",
    "show_recap_tags",
    "skip_filler_episodes",
    "skip_mixed_episodes",
    "skip_recap_episodes",
    "spoiler_protection",
    "show_tracking_in_synopsis",
    "show_watched_tags",
    "catalog_only",
    "simkl_enabled",
    "simkl_sync_progress",
    "sort_by_new_episodes",
    "sorted_catalogs",
    "rewatch_completed",
    "sync_unlisted",
    "title_language",
    "top_poster_key",
    "tracking_events_enabled",
    "tracking_events_threshold",
    "user_id",
}
_KITSU_FIELDS = {"kitsu_prefs_link_id", "kitsu_enabled", "kitsu_sync_progress"}
_GUEST_FIELDS = _CONNECTED_FIELDS - {
    "custom_catalogs_json",
    "mdblist_api_key",
    "ai_provider",
    "badge_style",
    "deepseek_api_key",
    "gemini_api_key",
    "rec_excluded_movie_genres",
    "rec_excluded_movie_genres__present",
    "rec_excluded_series_genres",
    "rec_excluded_series_genres__present",
    "rec_item_slots",
    "rec_theme_rows",
}
_GUEST_CATALOGS = {
    "anisync_search",
    "anisync_rec",
    "anisync_loved",
    "anisync_item_1",
    "anisync_item_2",
    "anisync_item_3",
    "anisync_spotlight",
    "anisync_schedule",
    "anisync_seasonal",
    "anisync_trending",
    "anisync_top_airing",
    "anisync_highest_rated",
    "anisync_most_popular",
}
_CONNECTED_CATALOGS = _GUEST_CATALOGS | {
    "anilist_favourites",
    "anisync_theme_1",
    "anisync_theme_2",
    "anisync_theme_3",
    "mal_watching",
    "mal_plan_to_watch",
    "mal_completed",
    "mal_on_hold",
    "mal_dropped",
    "anilist_watching",
    "anilist_planning",
    "anilist_completed",
    "anilist_paused",
    "anilist_dropped",
    "anilist_repeating",
    "simkl_watching",
    "simkl_plantowatch",
    "simkl_completed",
    "simkl_hold",
    "simkl_dropped",
    "comb_watching",
    "comb_plan_to_watch",
    "comb_completed",
    "comb_paused_on_hold",
    "comb_dropped",
}
_KITSU_CATALOGS = {"kitsu_current", "kitsu_planned", "kitsu_completed", "kitsu_on_hold", "kitsu_dropped", "kitsu_favourites"}
# configure.html updateFormValues() fills existing hidden controls. The submit handler uses FormData
# without adding keys. Update this set if the save script starts adding keys.
_JS_FIELDS = set()
# Legacy clients can still submit these. The current form uses catalog_configs for shape.
_LEGACY_SERVER_FIELDS = {"meta_artwork_provider", "dubbed_language", "cat_anisync_liked", "cat_anisync_theme"} | {f"shape_{cat}" for cat in POSSIBLE_CATS}
_UNRENDERED_CATALOGS = set()


class _PreferencesFields(HTMLParser):
    def __init__(self):
        super().__init__()
        self.inside = False
        self.found = False
        self.names = set()

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "form" and attrs.get("id") == "prefs-form":
            self.inside = self.found = True
        if (
            self.inside and attrs.get("form", "prefs-form") == "prefs-form"
            and tag in ("input", "select", "textarea") and attrs.get("name")
        ):
            self.names.add(attrs["name"])

    def handle_endtag(self, tag):
        if tag == "form":
            self.inside = False


class TestConfigureFieldFreeze(unittest.IsolatedAsyncioTestCase):
    async def test_guest_and_connected_payload_fields(self):
        app = create_app()
        slots = {"anisync_item_1", "anisync_item_2", "anisync_item_3"}
        theme_ids = {"anisync_theme_1", "anisync_theme_2", "anisync_theme_3"}
        for guest, kitsu, live, catalogs in (
            (True, False, False, _GUEST_CATALOGS),
            (False, False, True, _CONNECTED_CATALOGS),
            (False, True, True, _CONNECTED_CATALOGS | _KITSU_CATALOGS),
            # Without a Stremio or Nuvio link the slots and themes fold into fixed-name rows.
            (False, False, False, _CONNECTED_CATALOGS - slots - theme_ids | {"anisync_liked", "anisync_theme"}),
        ):
            with self.subTest(guest=guest, kitsu=kitsu, live=live):
                user = {
                    "uid": "guest_test" if guest else "connected_test",
                    "is_guest": guest,
                    "manifest_token": "fake_test_install_token",
                    "last_profile_sync": datetime.now(UTC).replace(tzinfo=None),
                }
                if not guest:
                    user.update(
                        mal_access_token="fake-mal", anilist_token="fake-anilist", simkl_access_token="fake-simkl",
                        mdblist_api_key="secret-mdblist-key-for-template-test",
                    )

                if kitsu:
                    user.update(kitsu_link_id="kitsu-link", kitsu_user_id="99")

                def find_user(query, *_args, document=user, **_kwargs):
                    if query.get("uid") == document["uid"] or query.get("manifest_token") == document["manifest_token"]:
                        return dict(document)
                    return None

                with (
                    patch.object(Config, "ANIMESCHEDULE_TOKEN", "test-token"),
                    patch("app.services.db.users.users_collection.find_one", side_effect=find_user),
                    patch("app.services.db.db") as session_db,
                    patch("app.routes.ui.routes.get_kitsu_grant", return_value={} if kitsu else None),
                    patch("app.routes.auth.access.owns_account", return_value=not guest),
                    patch("app.routes.ui.routes.owns_account", return_value=not guest),
                    patch("app.routes.ui.routes.grants", return_value=Mock(find_one=Mock(return_value=None))),
                    patch("app.services.recommendations.slots.live_row_names", return_value=live),
                ):
                    client = app.test_client()
                    if guest:
                        response = await client.get("/fake_test_install_token/configure")
                        session_db.get_collection.return_value.update_one.assert_called_once()
                    else:
                        with patch("app.routes.ui.routes.session", {"user": {"uid": user["uid"]}}):
                            response = await client.get("/fake_test_install_token/configure")
                self.assertEqual(response.status_code, 200)
                parser = _PreferencesFields()
                rendered = await response.get_data(as_text=True)
                self.assertNotIn("secret-mdblist-key-for-template-test", rendered)
                if not guest:
                    self.assertIn("A key is saved.", rendered)
                parser.feed(rendered)
                self.assertTrue(parser.found, "Missing #prefs-form")
                self.assertSetEqual(
                    parser.names | _JS_FIELDS,
                    ((_GUEST_FIELDS if guest else _CONNECTED_FIELDS) - (set() if live or guest else {"rec_item_slots"}))
                    | (_KITSU_FIELDS if kitsu else set()) | {f"cat_{cat}" for cat in catalogs} | _JS_FIELDS,
                )
        self.assertSetEqual(_CONNECTED_CATALOGS | _UNRENDERED_CATALOGS | _KITSU_CATALOGS, set(POSSIBLE_CATS))

    def test_server_reads_are_covered_by_payload_or_allowlist(self):
        reads = set()
        form_name = "form"
        for name in ("config_form.py", "routes.py"):
            tree = ast.parse((_ROOT / "app" / "routes" / "ui" / name).read_text())
            if name == "routes.py":
                tree = next(
                    node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name == "configure"
                )
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == form_name
                    and node.func.attr in {"get", "getlist"}
                ):
                    key = node.args[0]
                elif (
                    isinstance(node, ast.Compare)
                    and len(node.ops) == 1
                    and isinstance(node.ops[0], (ast.In, ast.NotIn))
                    and isinstance(node.comparators[0], ast.Name)
                    and node.comparators[0].id == form_name
                ):
                    key = node.left
                elif (
                    isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name) and node.value.id == form_name
                ):
                    key = node.slice
                else:
                    continue

                if isinstance(key, ast.Constant) and isinstance(key.value, str):
                    reads.add(key.value)
                elif isinstance(key, ast.Name) and name == "config_form.py" and key.id == "field":
                    reads.update(_CLEARABLE_FIELDS)
                elif ast.unparse(key) in {"f'cat_{cat}'", "f'shape_{catalog_id}'"}:
                    reads.update(f"{key.values[0].value}{cat}" for cat in POSSIBLE_CATS)
                else:
                    self.fail(f"Unclassified server form read in {name}:{node.lineno}: {ast.unparse(key)}")

        known = _CONNECTED_FIELDS | _KITSU_FIELDS | _JS_FIELDS | _LEGACY_SERVER_FIELDS | {f"cat_{cat}" for cat in _CONNECTED_CATALOGS}
        known |= {f"cat_{cat}" for cat in _UNRENDERED_CATALOGS | _KITSU_CATALOGS}
        self.assertSetEqual(reads - known, set(), "Server reads fields the form no longer posts")
