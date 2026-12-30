"""Web-UI-Sprachen: gleiche Schluessel, keine offenen Platzhalter."""
import importlib
from pathlib import Path
import re
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dreame_local" / "app"))
i18n = importlib.import_module("i18n")
web = importlib.import_module("web")
camera = importlib.import_module("camera")

PAGES = {"main": web.PAGE, "rooms": web.ROOMS_PAGE, "camera": camera._VIEWER_HTML}


class I18nTests(unittest.TestCase):
    def test_all_languages_have_the_same_keys(self):
        for language, table in i18n.TEXTS.items():
            self.assertEqual(set(table), set(i18n.TEXTS["de"]), language)

    def test_every_used_key_exists(self):
        for name, page in PAGES.items():
            used = set(re.findall(r"\{\{(\w+)\}\}", page)) | set(re.findall(r"\bT\.(\w+)", page))
            self.assertEqual(used - set(i18n.TEXTS["de"]), set(), name)

    def test_render_leaves_no_placeholders(self):
        for language in i18n.TEXTS:
            for name, page in PAGES.items():
                out = i18n.render(page, language)
                self.assertNotRegex(out, r"\{\{\w+\}\}", (language, name))
                self.assertNotIn("__I18N__", out)
                self.assertIn(f'<html lang="{language}">', out)

    def test_unknown_language_falls_back_to_german(self):
        for value in (None, "", "xx"):
            self.assertIs(i18n.texts(value), i18n.TEXTS["de"])


if __name__ == "__main__":
    unittest.main()
