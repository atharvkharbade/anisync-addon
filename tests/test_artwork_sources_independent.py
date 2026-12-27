import tests  # noqa: F401  isort: skip

import unittest

from app.lib.meta_providers import get_effective_meta_providers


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


if __name__ == "__main__":
    unittest.main()
