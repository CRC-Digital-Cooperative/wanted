"""2026.12.01e: phone layout (bottom nav, compact header) without touching desktop or the PWA manifest."""
import re
import unittest
from pathlib import Path

from wanted.server import MANIFEST
from wanted.util import APP_VERSION

PAGE = (Path(__file__).resolve().parent.parent / "templates" / "index.html").read_text(encoding="utf-8")


class MobileLayoutTest(unittest.TestCase):
    def test_viewport_and_breakpoint(self):
        self.assertIn("viewport-fit=cover", PAGE)
        self.assertRegex(PAGE, r"@media \(max-width:\s*640px\)")
        self.assertIn("env(safe-area-inset-bottom", PAGE)

    def test_mobile_pieces(self):
        for bit in ('id="bnav"', 'id="mtop"', 'id="m-menu"', 'id="m-refresh"', 'id="m-conn"',
                    "function buildBottomNav", "function openSheet", "function openActionsMenu"):
            self.assertIn(bit, PAGE)

    def test_hidden_on_desktop(self):
        # base rule hides the phone-only pieces; only the 640px block shows them
        self.assertRegex(PAGE, r"\.mtop,\s*\.mmeta,\s*\.bnav\s*\{\s*display:\s*none")

    def test_versions_match(self):
        m = re.search(r'PAGE_VERSION\s*=\s*"([^"]+)"', PAGE)
        self.assertEqual(m.group(1), APP_VERSION)
        self.assertRegex(APP_VERSION, r"^\d{4}\.\d{2}\.\d{2}")

    def test_manifest_unchanged(self):
        self.assertEqual(MANIFEST["display"], "standalone")
        self.assertEqual(MANIFEST["theme_color"], "#111827")
        self.assertIn('name="theme-color"', PAGE)


if __name__ == "__main__":
    unittest.main()
