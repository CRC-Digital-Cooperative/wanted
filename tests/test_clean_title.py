"""Copy/export name cleaning. Run: python3 -m unittest discover tests"""
import re
import shutil
import subprocess
import unittest
from pathlib import Path

from wanted.util import clean_title, copy_line, movie_line
from wanted.movies import classify

CASES = [
    ("Dexter: Resurrection", "Dexter Resurrection"),
    ("9-1-1", "9-1-1"),
    ("Grey's Anatomy", "Greys Anatomy"),
    ("CIA (2026)", "CIA 2026"),
    ("Nashville", "Nashville"),
    ("Law & Order: Special Victims Unit", "Law Order Special Victims Unit"),
    ("Pokémon: Horizons", "Pokémon Horizons"),
    ("S.W.A.T.", "SWAT"),
    ("  What  If...?  ", "What If"),
    ("Face/Off", "Face Off"),
    ('"Weird Al" [Live]!', "Weird Al Live"),
]


class CleanTitle(unittest.TestCase):
    def test_examples(self):
        for raw, want in CASES:
            self.assertEqual(clean_title(raw), want, raw)

    def test_lines(self):
        self.assertEqual(copy_line("Dexter: Resurrection", 2, 5), "Dexter Resurrection S02E05")
        self.assertEqual(copy_line("9-1-1", 9, 7), "9-1-1 S09E07")
        self.assertEqual(copy_line("Show", 1, 105), "Show S01E105")
        self.assertEqual(movie_line("John Wick: Chapter 2", 2017), "John Wick Chapter 2 2017")
        self.assertEqual(movie_line("Harry Potter and the Philosopher's Stone", 2001),
                         "Harry Potter and the Philosophers Stone 2001")
        self.assertEqual(movie_line("Untitled", None), "Untitled")

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_page_matches_python(self):
        page = (Path(__file__).resolve().parent.parent / "templates" / "index.html").read_text(encoding="utf-8")
        m = re.search(r"(function cleanTitle\(t\) \{.*?\n    \})", page, re.S)
        self.assertTrue(m, "cleanTitle not found in index.html")
        import json
        js = m.group(1) + "\nconsole.log(JSON.stringify(" + json.dumps([c[0] for c in CASES]) + ".map(cleanTitle)));"
        out = subprocess.run(["node", "-e", js], capture_output=True, text=True, check=True).stdout
        self.assertEqual(json.loads(out), [c[1] for c in CASES])


class Classify(unittest.TestCase):
    def rd(self, *types, country="US", companies=()):
        return {"release_dates": {"results": [{"iso_3166_1": country, "release_dates": [{"type": t} for t in types]}]},
                "production_companies": [{"name": c} for c in companies]}

    def test_types(self):
        self.assertEqual(classify(self.rd(3, 4, 5)), "theatrical")
        self.assertEqual(classify(self.rd(4, companies=["Netflix"])), "streaming")
        self.assertEqual(classify(self.rd(2, 4, companies=["Netflix"])), "streaming")
        self.assertEqual(classify(self.rd(6)), "tv")
        self.assertEqual(classify(self.rd(4, companies=["Hallmark Media"])), "tv")
        self.assertEqual(classify(self.rd(3, country="GB")), "theatrical")
        self.assertEqual(classify({}), "other")


if __name__ == "__main__":
    unittest.main()
