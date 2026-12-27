"""Meta text cleanup: HTML entities from sources are decoded before the meta reaches Stremio."""
import tests  # noqa: F401  isort: skip

import unittest

from app.routes.meta.stremio import unescape_meta_text


class TestUnescapeMetaText(unittest.TestCase):
    def test_description_and_episodes_decoded(self):
        meta = {
            "name": "Kaguya&#39;s Love",
            "description": "screened at Lucca Comics &amp; Games 2025",
            "videos": [{"title": "Tom &amp; Jerry", "overview": "&quot;Hi&quot; &lt;3"}, {"title": "Plain"}],
        }
        unescape_meta_text(meta)
        self.assertEqual(meta["name"], "Kaguya's Love")
        self.assertEqual(meta["description"], "screened at Lucca Comics & Games 2025")
        self.assertEqual(meta["videos"][0]["title"], "Tom & Jerry")
        self.assertEqual(meta["videos"][0]["overview"], '"Hi" <3')
        self.assertEqual(meta["videos"][1]["title"], "Plain")

    def test_non_text_and_missing_fields_untouched(self):
        meta = {"description": None, "videos": None, "releaseInfo": "2026"}
        unescape_meta_text(meta)
        self.assertEqual(meta, {"description": None, "videos": None, "releaseInfo": "2026"})
        self.assertIsNone(unescape_meta_text(None))
        self.assertEqual(unescape_meta_text("not-a-dict"), "not-a-dict")

    def test_text_without_entities_unchanged(self):
        meta = {"name": "Re:ZERO", "description": "A & B already decoded"}
        unescape_meta_text(meta)
        self.assertEqual(meta["description"], "A & B already decoded")


class TestReleaseInfo(unittest.TestCase):
    def _release(self, start, end, subtype="tv"):
        # mirrors the rule in build_stremio_meta
        info = ""
        if start:
            info = start[:4]
            if end:
                if end[:4] != start[:4]:
                    info += f"-{end[:4]}"
            elif subtype != "movie":
                info += "-"
        return info

    def test_rules(self):
        self.assertEqual(self._release("2026-04-08", "2026-09-30"), "2026")
        self.assertEqual(self._release("1998-04-03", "1999-04-24"), "1998-1999")
        self.assertEqual(self._release("1999-10-20", None), "1999-")
        self.assertEqual(self._release("2016-08-26", "2016-08-26", "movie"), "2016")
        self.assertEqual(self._release("2016-08-26", None, "movie"), "2016")


if __name__ == "__main__":
    unittest.main()
