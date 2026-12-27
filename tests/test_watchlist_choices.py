"""Saving with a hidden tracker must retain its individual row choices."""
import tests  # noqa: F401  isort: skip

import unittest
from html.parser import HTMLParser
from pathlib import Path

from jinja2 import Environment, FileSystemLoader

from app.lib.starter_lineups import CATALOG_EDITOR_ROWS
from app.routes.ui.config_form import _catalog_form_changes


class CatalogForm(HTMLParser):
    def __init__(self, user):
        super().__init__()
        self.fields = {}
        self.rows = []
        env = Environment(loader=FileSystemLoader(Path(__file__).resolve().parents[1] / "templates"))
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
