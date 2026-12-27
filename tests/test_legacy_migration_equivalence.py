"""Randomised check: converting old settings must not change anything a user sees, for every catalog."""
import tests  # noqa: F401  isort: skip

import copy
import random
import unittest

from app.lib.meta_providers import get_effective_meta_providers
from app.routes.catalog.sorting.preferences import (
    get_catalog_sorting,
    is_catalog_dubbed_enabled,
    is_catalog_shuffle_enabled,
)
from app.routes.manifest.catalogs import get_configured_catalog
from app.routes.ui.config_form import POSSIBLE_CATS
from app.services.db.legacy_settings_migration import migrate_user_doc

# default_category_key each handler passes today, written out independently of the migration module
_STATUS = {"watching": "watching", "repeating": "watching", "plan_to_watch": "planning", "planning": "planning",
           "plantowatch": "planning", "planned": "planning", "current": "watching", "completed": "completed", "on_hold": "on_hold", "paused": "on_hold",
           "hold": "on_hold", "paused_on_hold": "on_hold", "dropped": "dropped"}


def handler_key(cat):
    if cat in ("anisync_rec", "anisync_loved", "anisync_liked", "anisync_item_1", "anisync_item_2", "anisync_item_3",
               "anisync_theme_1", "anisync_theme_2", "anisync_theme_3"):
        return None
    if cat.startswith("anisync_"):
        return "watching"
    prefix, _, status = cat.partition("_")
    return _STATUS.get(status, "watching")


SORTS = ["default", "score", "release_date", "airing_date", "episodes", "title", "last_updated", "bogus"]


def card_shape(user, cat):  # same expression as format_catalog_metas
    cfg = (user.get("catalog_configs") or {}).get(cat, {})
    return bool(cfg.get("shape") == "landscape" or (user.get("catalog_shapes") or {}).get(cat) == "landscape")


def card_art(user, cat):  # same precedence as format_catalog_metas
    v = (user.get("catalog_poster_arts") or {}).get(cat)
    if v is None:
        v = (user.get("catalog_configs") or {}).get(cat, {}).get("poster_art")
    return v is False or v in ("false", "off", "clean", "none")


def poster_provider(user):  # same as get_poster_url without an override
    p = user.get("poster_provider") or ("rpdb" if user.get("rpdb_api_key") else "none")
    return "top_poster" if p in ("topposters", "top_poster") else p


def view(user):
    out = {"providers": get_effective_meta_providers(user), "poster": poster_provider(user)}
    cfgs, shapes = user.get("catalog_configs") or {}, user.get("catalog_shapes") or {}
    titles, places = user.get("catalog_titles") or {}, user.get("catalog_placements") or {}
    for cat in POSSIBLE_CATS:
        m = get_configured_catalog({"id": cat, "name": "N", "type": "anime", "extra": []}, cfgs, shapes, titles, places)
        out[cat] = (is_catalog_shuffle_enabled(user, cat), is_catalog_dubbed_enabled(user, cat),
                    get_catalog_sorting(user, cat, handler_key(cat)), card_shape(user, cat), card_art(user, cat),
                    m.get("posterShape"), m.get("name"), m.get("showInHome"))
    return out


def random_user(rng):
    cats = POSSIBLE_CATS
    def pick():
        return rng.sample(cats, rng.randint(0, 6))
    u = {"uid": "zz_eq", "metadata_provider": rng.choice(["kitsu", "custom", "mal"])}
    if rng.random() < .5:
        u["catalog_configs"] = {c: {k: v for k, v in {
            "shape": rng.choice(["poster", "landscape", None]), "title": rng.choice(["", "My", None]),
            "placement": rng.choice(["all", "discover_only", "", None]), "shuffle": rng.choice([True, False, None]),
            "sort_by": rng.choice(SORTS + [None]), "sort_order": rng.choice(["asc", "desc"]),
            "poster_art": rng.choice([False, None]), "audio": rng.choice(["dubbed", "all", None])}.items() if v is not None}
            for c in pick()}
    if rng.random() < .5:
        u["catalog_shapes"] = {c: rng.choice(["poster", "landscape"]) for c in pick()}
    if rng.random() < .4:
        u["catalog_titles"] = {c: rng.choice(["", "Old title"]) for c in pick()}
    if rng.random() < .4:
        u["catalog_placements"] = {c: rng.choice(["all", "discover_only"]) for c in pick()}
    if rng.random() < .4:
        u["catalog_shuffles"] = {c: rng.choice([True, False]) for c in pick()}
    if rng.random() < .4:
        u["catalog_sorts"] = {c: {"by": rng.choice(SORTS), "order": rng.choice(["asc", "desc"])} for c in pick()}
    if rng.random() < .4:
        u["catalog_poster_arts"] = {c: rng.choice([False, True]) for c in pick()}
    if rng.random() < .4:
        u["shuffle_discovery_catalogs"] = rng.choice([True, False])
    if rng.random() < .5:
        u["custom_sort_enabled"] = rng.choice([True, False])
        for k in ("watching", "planning", "completed", "on_hold", "dropped"):
            u[f"custom_sort_{k}_by"] = rng.choice(SORTS)
            u[f"custom_sort_{k}_order"] = rng.choice(["asc", "desc"])
    if rng.random() < .3:
        u["meta_artwork_provider"] = rng.choice(["anilist", "kitsu", "mal", "tvdb"])
    if rng.random() < .3:
        u["meta_poster_provider"] = rng.choice(["anilist", "kitsu", "mal", "tvdb"])
    if rng.random() < .3:
        u["meta_backdrop_provider"] = rng.choice(["anilist", "fanart", "cinemeta", "tvdb"])
    if rng.random() < .4:
        u["rpdb_api_key"] = "k"
    if rng.random() < .4:
        u["poster_provider"] = rng.choice(["rpdb", "none", "topposters", "top_poster", ""])
    return u


def apply(user):
    s, un = migrate_user_doc(copy.deepcopy(user))
    new = copy.deepcopy(user)
    for k in un:
        new.pop(k, None)
    new.update(s)
    return new


OLD_FIELDS = ("catalog_shapes", "catalog_titles", "catalog_placements", "catalog_shuffles", "catalog_sorts",
              "catalog_poster_arts", "shuffle_discovery_catalogs", "custom_sort_enabled", "meta_artwork_provider")


class TestMigrationEquivalence(unittest.TestCase):
    def test_random_users_see_no_change(self):
        rng = random.Random(1234)
        for i in range(3000):
            u = random_user(rng)
            # E1 only mattered when the custom provider read meta_artwork_provider; that read is already removed,
            # so compare against the pre-removal rule by folding it in for the "before" view.
            before_user = copy.deepcopy(u)
            if before_user.get("metadata_provider") == "custom" and not before_user.get("meta_poster_provider"):
                before_user["meta_poster_provider"] = before_user.get("meta_artwork_provider") or None
                if before_user["meta_poster_provider"] is None:
                    before_user.pop("meta_poster_provider")
            before, after_user = view(before_user), apply(u)
            after = view(after_user)
            for k in before:
                b_val, a_val = before[k], after[k]
                cfg_shape = ((u.get("catalog_configs") or {}).get(k) or {}).get("shape")
                old_shape = (u.get("catalog_shapes") or {}).get(k)
                if k in POSSIBLE_CATS and cfg_shape and old_shape and cfg_shape != old_shape:
                    # Already contradictory today (manifest follows catalog_configs, cards follow "either is landscape").
                    # The conversion keeps the card behaviour (landscape).
                    b_val, a_val = b_val[:5] + b_val[6:], a_val[:5] + a_val[6:]
                self.assertEqual(b_val, a_val, f"user #{i} differs on {k}:\n{u}")
            for f in OLD_FIELDS:
                self.assertNotIn(f, after_user, f"user #{i} keeps {f}")
            self.assertFalse(any(k.startswith("custom_sort_") for k in after_user))

    def test_conversion_is_idempotent(self):
        rng = random.Random(99)
        for _ in range(500):
            once = apply(random_user(rng))
            s, un = migrate_user_doc(copy.deepcopy(once))
            twice = copy.deepcopy(once)
            for k in un:
                twice.pop(k, None)
            twice.update(s)
            self.assertEqual(view(once), view(twice))


if __name__ == "__main__":
    unittest.main()
