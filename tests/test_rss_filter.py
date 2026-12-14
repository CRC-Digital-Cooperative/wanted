"""Need to find: filter missing episodes by RSS status (In RSS / Too new / Other)."""
import re
import unittest
from pathlib import Path

PAGE = (Path(__file__).resolve().parent.parent / "templates" / "index.html").read_text(encoding="utf-8")


class RssFilterTest(unittest.TestCase):
    def test_dropdown_sits_with_the_others(self):
        bar = re.search(r'<section id="view-wanted".*?</div>', PAGE, re.S).group(0)
        sel = re.search(r'<select[^>]+id="wanted-feed".*?</select>', bar, re.S).group(0)
        self.assertIn('class="sort-box hidden"', sel)      # only shown once a feed is set up
        for value, label in (("", "Any RSS status"), ("rss", "In RSS"), ("new", "Too new"), ("other", "Other (no RSS badge)")):
            self.assertRegex(sel, rf'<option value="{value}"[^>]*>{re.escape(label)}</option>')
        self.assertLess(bar.index('id="wanted-state"'), bar.index('id="wanted-feed"'))

    def test_matches_the_badges(self):
        # Same rule as the row badges: only plain missing episodes get In RSS / Too new.
        self.assertIn('function epFeed(e) { return epState(e) !== "missing" ? "other" : (e.rss ? "rss" : "new"); }', PAGE)
        self.assertIn('$("#wanted-feed").addEventListener("change", renderWanted);', PAGE)
        self.assertIn("s.missing.filter(e => epFeed(e) === wfeed)", PAGE)
        self.assertIn('feedSel.classList.toggle("hidden", !rssOn()); if (!rssOn()) feedSel.value = "";', PAGE)


if __name__ == "__main__":
    unittest.main()
