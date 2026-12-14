"""Release builds take their shown version from the release tag."""
import importlib.util
import shutil
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("stamp_version", ROOT / "packaging" / "stamp_version.py")
sv = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sv)


class StampVersionTest(unittest.TestCase):
    def test_tag_to_version(self):
        self.assertEqual(sv.version_from_tag("V2026.12.14"), "2026.12.14")
        self.assertEqual(sv.version_from_tag("v2026.12.03b"), "2026.12.03b")
        with self.assertRaises(SystemExit):
            sv.version_from_tag('v1"; alert(1)')

    def test_stamps_both_files(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            for rel in ("wanted/util.py", "templates/index.html"):
                (root / rel).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy(ROOT / rel, root / rel)
            sv.stamp("2099.01.02", root)
            self.assertIn('\nAPP_VERSION = "2099.01.02"\n', (root / "wanted/util.py").read_text(encoding="utf-8"))
            self.assertIn('const PAGE_VERSION = "2099.01.02";', (root / "templates/index.html").read_text(encoding="utf-8"))

    def test_windows_line_endings(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            for rel in ("wanted/util.py", "templates/index.html"):
                (root / rel).parent.mkdir(parents=True, exist_ok=True)
                text = (ROOT / rel).read_text(encoding="utf-8").replace("\n", "\r\n")
                with open(root / rel, "w", encoding="utf-8", newline="") as f:
                    f.write(text)
            sv.stamp("2099.01.02", root)
            self.assertIn('\r\nAPP_VERSION = "2099.01.02"\r\n', open(root / "wanted/util.py", encoding="utf-8", newline="").read())


if __name__ == "__main__":
    unittest.main()
