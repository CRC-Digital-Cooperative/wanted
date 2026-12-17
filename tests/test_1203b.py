"""2026.12.03b: feedback via GitHub Issues only (plain link), Copy app info, issue forms."""
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
PAGE = (ROOT / "templates" / "index.html").read_text(encoding="utf-8")
from wanted.util import APP_VERSION  # noqa: E402
TPL = ROOT / ".github" / "ISSUE_TEMPLATE"


class FeedbackLinkTest(unittest.TestCase):
    def test_constants(self):
        from wanted import util
        self.assertEqual(util.ISSUES_URL, "https://github.com/CRC-Digital-Cooperative/wanted/issues/new/choose")
        self.assertEqual(util.SUPPORT_URL, "https://ko-fi.com/celliotth")
        self.assertRegex(util.APP_VERSION, r"^\d{4}\.\d{2}\.\d{2}")
        self.assertIn(f'const PAGE_VERSION = "{util.APP_VERSION}"', PAGE)

    def test_footer_link_is_plain_and_secondary(self):
        tag = re.search(r'<a[^>]+id="issues-link"[^>]*>', PAGE).group(0)
        self.assertIn('target="_blank"', tag)
        self.assertIn('rel="noopener noreferrer"', tag)
        self.assertIn('referrerpolicy="no-referrer"', tag)
        self.assertIn('class="feedback-pill"', tag)
        self.assertNotIn("support-pill", tag)
        # sits right after the support pill in the footer
        footer = re.search(r"<footer>.*?</footer>", PAGE, re.S).group(0)
        self.assertLess(footer.index('id="donate-link"'), footer.index('id="issues-link"'))
        # outline style: transparent background with a border, not the filled support colour
        css = re.search(r"\.feedback-pill \{[^}]*\}", PAGE).group(0)
        self.assertIn("background: transparent", css)
        self.assertIn("border:", css)
        self.assertNotIn("--support", css)

    def test_everywhere_support_is(self):
        self.assertIn('label: ISSUES_TEXT, note: "GitHub", onClick: openIssues', PAGE)
        self.assertEqual(PAGE.count("onClick: openIssues"), 2)        # More sheet + actions menu
        self.assertEqual(PAGE.count("onClick: openSupport"), 2)
        self.assertIn("${supportPill()}${issuesPill()}", PAGE)        # About
        self.assertIn('window.open(f.url, "_blank", "noopener,noreferrer")', PAGE)

    def test_only_github_issue_urls_accepted(self):
        self.assertIn(r"/^https:\/\/github\.com\/", PAGE)

    def test_nothing_sent(self):
        # no request goes to github from the app: no fetch/XHR/beacon with an absolute URL
        self.assertNotRegex(PAGE, r"(fetch|sendBeacon|XMLHttpRequest)\([^)]*github")
        self.assertIn("Nothing is sent automatically", PAGE)

    def test_app_info_text_is_limited(self):
        fn = re.search(r"function appInfoText\(\) \{.*?\n    \}", PAGE, re.S).group(0)
        for bad in ("url", "host", "token", "title", "count", "user", "name", "location"):
            self.assertNotIn(bad, fn.lower(), bad)
        self.assertIn("i.version", fn)
        self.assertIn("i.media", fn)
        self.assertIn("i.downloads", fn)


class AppInfoTest(unittest.TestCase):
    def cfg(self, text):
        from wanted import config as CF
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "config.ini"
            p.write_text(text, encoding="utf-8")
            return CF.Config(p)

    def test_kinds_only(self):
        from wanted.server import app_info
        secret_url = "http://192.168.7.7:32400"
        c = self.cfg(f"[media]\nbackend = plex\n[plex]\nurl = {secret_url}\ntoken = SECRET-TOKEN-123\n"
                     "[downloads]\nclient = qbittorrent\n[qbittorrent]\nurl = http://10.1.2.3:8080\npassword = hunter2\n")
        info = app_info(c)
        self.assertEqual(set(info), {"version", "media", "downloads"})
        self.assertEqual(info["media"], "Plex")
        self.assertEqual(info["downloads"], "qBittorrent")
        blob = json.dumps(info)
        for s in ("192.168", "10.1.2.3", "SECRET", "hunter2", "32400", "8080"):
            self.assertNotIn(s, blob)

    def test_none_and_jellyfin(self):
        from wanted.server import app_info
        self.assertEqual(app_info(self.cfg("[media]\nbackend = none\n[downloads]\nclient = none\n"))["media"], "No media server")
        self.assertEqual(app_info(self.cfg("[media]\nbackend = none\n[downloads]\nclient = none\n"))["downloads"], "None")
        self.assertEqual(app_info(self.cfg("[media]\nbackend = jellyfin\n[downloads]\nclient = sabnzbd\n[sabnzbd]\nurl = http://127.0.0.1:8080\n"))["media"], "Jellyfin")


class IssueFormsTest(unittest.TestCase):
    def test_files(self):
        for f in ("bug_report.yml", "feature_request.yml", "config.yml"):
            self.assertTrue((TPL / f).is_file(), f)
        self.assertRegex((TPL / "config.yml").read_text(encoding="utf-8"), r"(?m)^blank_issues_enabled: false\s*$")

    def test_bug_form_fields(self):
        t = (TPL / "bug_report.yml").read_text(encoding="utf-8")
        self.assertRegex(t, r"(?m)^name: ")
        self.assertRegex(t, r"(?m)^description: ")
        self.assertRegex(t, r"(?m)^body:")
        for fid in ("version", "media", "downloads", "device", "steps", "expected", "actual"):
            self.assertRegex(t, rf"(?m)^\s+id: {fid}$", fid)
        for word in ("Plex", "Jellyfin", "No media server", "qBittorrent", "NZBGet", "Phone", "Desktop"):
            self.assertIn(word, t)
        low = t.lower()
        for warn in ("token", "ip addresses", "titles", "don't paste"):
            self.assertIn(warn, low)
        self.assertNotIn("\t", t)

    def test_feature_form(self):
        t = (TPL / "feature_request.yml").read_text(encoding="utf-8")
        self.assertRegex(t, r"(?m)^name: ")
        self.assertRegex(t, r"(?m)^body:")
        self.assertIn("id: idea", t)
        self.assertNotIn("\t", t)

    def test_forms_have_no_outside_hosts(self):
        for f in TPL.iterdir():
            for host in re.findall(r"https?://([A-Za-z0-9.-]+)", f.read_text(encoding="utf-8")):
                self.assertEqual(host, "github.com", f.name)


class BootstrapTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        t = Path(cls.tmp.name)
        (t / "data").mkdir()
        s = socket.socket(); s.bind(("127.0.0.1", 0)); cls.port = s.getsockname()[1]; s.close()
        (t / "config.ini").write_text(f"[server]\nhost = 127.0.0.1\nport = {cls.port}\ndaily_refresh = off\n"
                                      "[media]\nbackend = none\n[downloads]\nclient = none\n", encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if k not in ("PLEX_TOKEN", "TMDB_TOKEN")}
        env["WANTED_DATA_DIR"] = str(t / "data")
        cls.log = open(t / "out.log", "w+")
        cls.proc = subprocess.Popen([sys.executable, str(ROOT / "plex_wanted.py"), "--config", str(t / "config.ini")],
                                    cwd=str(ROOT), env=env, stdout=cls.log, stderr=subprocess.STDOUT)
        for _ in range(100):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{cls.port}/api/version", timeout=1).read(); break
            except Exception:
                time.sleep(0.1)

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        try:
            cls.proc.wait(5)
        except Exception:
            cls.proc.kill()
        cls.log.close(); cls.tmp.cleanup()

    def test_bootstrap(self):
        d = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{self.port}/api/bootstrap", timeout=10).read())
        self.assertEqual(d["feedback"]["url"], "https://github.com/CRC-Digital-Cooperative/wanted/issues/new/choose")
        self.assertEqual(d["app_info"], {"version": APP_VERSION, "media": "No media server", "downloads": "None"})
        self.assertEqual(d["donate"]["url"], "https://ko-fi.com/celliotth")

    def test_csp_unchanged(self):
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/", timeout=10) as r:
            csp = r.headers.get("Content-Security-Policy", "")
        self.assertIn("connect-src 'self'", csp)
        self.assertNotIn("github", csp)


if __name__ == "__main__":
    unittest.main()
