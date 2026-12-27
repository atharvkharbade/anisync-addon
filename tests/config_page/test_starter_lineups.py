import tests  # noqa: F401  isort: skip

import unittest
from html.parser import HTMLParser
from pathlib import Path

from jinja2 import Environment, FileSystemLoader

from app.lib.starter_lineups import CATALOG_EDITOR_ROWS, build_starter_lineups, has_catalog_editor
from app.routes.ui.config_form import _catalog_form_changes


class TestStarterLineups(unittest.TestCase):
    def lineups(self, user, **state):
        defaults = {"kitsu_connected": False, "kitsu_expired": False}
        return build_starter_lineups(user, **(defaults | state))

    def test_mal_only_counts_and_labels(self):
        starter = self.lineups({
            "mal_access_token": "fixture", "combine_watchlists": True,
            "catalog_placements": {"mal_watching": "discover_only"},
            "catalog_configs": {"mal_watching": {"title": "My shows"}},
        })
        minimal, balanced, _ = starter["lineups"]
        self.assertEqual((minimal["catalogs"], minimal["home"]), (3, 1))
        self.assertEqual(minimal["rows"][0]["label"], "My shows")
        self.assertEqual([row["id"] for row in minimal["rows"]], ["mal_watching", "anisync_rec", "anisync_search"])
        self.assertEqual((balanced["catalogs"], balanced["home"]), (9, 7))
        self.assertEqual(starter["syncTrackers"], ["mal"])

    def test_two_trackers_use_tracker_specific_ids_until_combined(self):
        user = {"anilist_token": "fixture", "simkl_access_token": "fixture"}
        prefixes = [row["id"] for row in self.lineups(user)["lineups"][1]["rows"][:6]]
        self.assertIn("anilist_planning", prefixes)
        self.assertIn("simkl_plantowatch", prefixes)
        combined = self.lineups({**user, "combine_watchlists": True})
        self.assertEqual([row["id"] for row in combined["lineups"][0]["rows"][:1]], ["comb_watching"])
        self.assertEqual([row["id"] for row in combined["lineups"][2]["rows"] if row["group"] == "Your lists"], [
            "comb_watching", "comb_plan_to_watch", "comb_completed", "comb_paused_on_hold", "comb_dropped",
        ])

    def test_kitsu_grant_controls_lists_and_sync(self):
        starter = self.lineups({"kitsu_link_id": "link"}, kitsu_connected=True)
        self.assertEqual(starter["lineups"][1]["rows"][1]["id"], "kitsu_planned")
        self.assertEqual(starter["syncTrackers"], ["kitsu"])
        self.assertNotIn("kitsu", self.lineups({}, kitsu_connected=True)["syncTrackers"])
        expired = self.lineups({"kitsu_link_id": "link"}, kitsu_connected=True, kitsu_expired=True)
        # No usable lists: Minimal falls back to Top Picks, Trending, Seasonal and Search.
        self.assertEqual([row["id"] for row in expired["lineups"][0]["rows"]],
                         ["anisync_rec", "anisync_trending", "anisync_seasonal", "anisync_search"])
        self.assertEqual(expired["syncTrackers"], [])

    def test_read_only_simkl_can_offer_lists_but_cannot_setup_progress_sync(self):
        starter = self.lineups({"simkl_access_token": "simkl_at_fixture", "simkl_scope": "media:read"})
        self.assertEqual(starter["lineups"][0]["rows"][0]["id"], "simkl_watching")
        self.assertEqual(starter["syncTrackers"], [])

    def test_everything_honors_slot_limit_and_saved_placement_without_counting_search_in_home(self):
        starter = self.lineups({"rec_item_slots": "1", "catalog_configs": {
            "anisync_item_1": {"placement": "discover_only"},
        }})
        everything = starter["lineups"][2]
        slots = [row for row in everything["rows"] if row["id"].startswith("anisync_item_")]
        self.assertEqual([row["id"] for row in slots], ["anisync_item_1"])
        self.assertEqual(slots[0]["ids"], ["anisync_item_1"])
        self.assertEqual(slots[0]["label"], "Because You Watched")
        self.assertFalse(slots[0]["home"])
        self.assertFalse(slots[0]["conditional"])
        self.assertEqual(everything["home"], everything["catalogs"] - 2)
        # Signed-in accounts always get the editor (imported rows need it); guests with nothing on do not.
        self.assertTrue(has_catalog_editor({"enable_search": False}, False))
        self.assertFalse(has_catalog_editor({"is_guest": True, "enable_search": False, "enable_discovery_catalogs": False}, False))

    def test_existing_form_retains_omitted_rows_and_per_catalog_settings(self):
        user = {
            "catalogs": ["mal_completed", "kitsu_current", "anisync_search"],
            "catalogs_order": ["mal_completed", "kitsu_current", "anisync_search"],
            "catalog_configs": {"mal_completed": {"shape": "landscape", "title": "Done"}},
        }
        draft = _catalog_form_changes(user, {
            "sorted_catalogs": "mal_watching,mal_completed,anisync_search", "cat_mal_watching": "on",
            "enable_search": "false", "catalog_configs": "{}",
        }, edit_kitsu=False)
        self.assertIn("kitsu_current", draft["catalogs"])
        self.assertNotIn("anisync_search", draft["catalogs"])
        self.assertNotIn("mal_completed", draft["catalogs"])
        self.assertEqual(draft["catalog_configs"], user["catalog_configs"])


class TestListlessLineups(unittest.TestCase):
    def test_guest_lineups_are_discover_only(self):
        from app.lib.starter_lineups import build_starter_lineups
        starter = build_starter_lineups({"is_guest": True}, kitsu_connected=False, kitsu_expired=False)
        for lineup in starter["lineups"]:
            self.assertFalse([row for row in lineup["rows"] if row["group"] == "Recommendations"])
        self.assertEqual(starter["lineups"][2]["catalogs"], 8)
        self.assertEqual(starter["syncTrackers"], [])

    def test_playback_only_lineups_keep_recommendations(self):
        from app.lib.starter_lineups import build_starter_lineups
        starter = build_starter_lineups({}, kitsu_connected=False, kitsu_expired=False)
        self.assertEqual(starter["lineups"][1]["rows"][0]["id"], "anisync_rec")

    def test_lineup_posters_present_and_populated(self):
        from app.lib.starter_lineups import build_starter_lineups
        for user in [{}, {"is_guest": True}, {"mal_access_token": "token"}]:
            starter = build_starter_lineups(user, kitsu_connected=False, kitsu_expired=False)
            for lineup in starter["lineups"]:
                self.assertIn("posters", lineup)
                self.assertEqual(len(lineup["posters"]), 6)
                for poster_url in lineup["posters"]:
                    self.assertTrue(poster_url.startswith("https://"))


class CatalogForm(HTMLParser):
    def __init__(self, user):
        super().__init__()
        self.fields = {}
        self.rows = []
        env = Environment(loader=FileSystemLoader(Path(__file__).resolve().parents[2] / "templates"))
        self.feed(env.get_template("configure/_catalogs.html").render(
            user=user, catalog_editor_visible=True, catalog_editor_rows=CATALOG_EDITOR_ROWS,
            anilist_vocab={"genres": [], "tags": []}, content_regions=[],
        ))
        self.fields["sorted_catalogs"] = ",".join(self.rows)

    def handle_starttag(self, tag, attrs):
        if tag != "input":
            return
        attrs = dict(attrs)
        name = attrs.get("name", "")
        if name.startswith("cat_"):
            self.rows.append(name[4:])
            if "checked" in attrs:
                self.fields[name] = "on"
        elif name == "preserve_watchlist_rows":
            self.fields[name] = attrs["value"]


class WatchlistChoices(unittest.TestCase):
    def test_legacy_combined_defaults_exclude_favourites(self):
        user = dict(anilist_token="fixture", mal_access_token="fixture", combine_watchlists=True,
                    catalogs=["comb_watching"])
        fields = CatalogForm(user).fields
        self.assertIn("cat_anilist_watching", fields)
        self.assertNotIn("cat_anilist_favourites", fields)
        self.assertNotIn("cat_comb_completed", fields)

    def test_hidden_choices_round_trip_including_empty_selection(self):
        for selected in (["anilist_watching"], []):
            with self.subTest(selected=selected):
                user = dict(anilist_token="fixture", mal_access_token="fixture", catalogs=selected)
                form = CatalogForm(user).fields
                user.update(combine_watchlists=True, anilist_enabled=False)
                user.update(_catalog_form_changes(user, form, edit_kitsu=False))
                form = CatalogForm(user).fields
                user.update(combine_watchlists=False)
                user.update(_catalog_form_changes(user, form, edit_kitsu=False))
                user.update(anilist_enabled=True)
                fields = CatalogForm(user).fields
                self.assertEqual([k[4:] for k in fields if k.startswith("cat_anilist_")], selected)
