"""2026.12.02: Jellyfin, other download clients, privacy lockdown, donate link,
imported ratings and What to watch."""
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import wanted.db as D
from wanted import config as CF, downloaders as DL, foryou as FY, httputil as H, jellyfin as J
from wanted import privacy, ratings_import as RI, watchnext as W

ROOT = Path(__file__).resolve().parent.parent
PAGE = (ROOT / "templates" / "index.html").read_text(encoding="utf-8")


def cfg_from(text: str):
    d = tempfile.mkdtemp()
    p = Path(d) / "config.ini"
    p.write_text(text, encoding="utf-8")
    c = CF.Config(p)
    return c


SECRET_ENV = ("PLEX_TOKEN", "TMDB_TOKEN", "JELLYFIN_API_KEY", "QBIT_PASSWORD", "SABNZBD_API_KEY",
              "TRANSMISSION_PASSWORD", "DELUGE_PASSWORD", "SABNZBD_PASSWORD", "NZBGET_PASSWORD")


def clean_env():
    for k in SECRET_ENV:
        os.environ.pop(k, None)


# ---------------------------------------------------------------------------
# a tiny local mock server for the download clients (127.0.0.1 only)
# ---------------------------------------------------------------------------

def wait_until_up(cls, path):
    """Wait for the test app to answer; if it never does, stop it and fail setup with its log."""
    for _ in range(150):
        if cls.proc.poll() is not None:
            break
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{cls.port}{path}", timeout=1).read()
            return
        except Exception:
            time.sleep(0.1)
    cls.log.flush()
    cls.log.seek(0)
    tail = cls.log.read()[-3000:]
    cls.tearDownClass()
    raise RuntimeError("The test copy of Wanted didn't start:\n" + tail)


def keep_env(test, keys):
    """Put these environment variables back the way they were when the test ends."""
    saved = {k: os.environ.get(k) for k in keys}

    def restore():
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    test.addCleanup(restore)

class Mock(BaseHTTPRequestHandler):
    seen = []
    tr_session = "sess-123"

    def log_message(self, *a):
        pass

    def _send(self, code, obj, headers=None):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        Mock.seen.append(("GET", self.path))
        if self.path.startswith("/api?"):
            q = dict(x.split("=", 1) for x in self.path.split("?", 1)[1].split("&"))
            if q.get("mode") == "version":
                return self._send(200, {"version": "4.3.3"})
            if q.get("apikey") != "sabkey-fake":
                return self._send(200, {"status": False, "error": "API Key Incorrect"})
            if q["mode"] == "queue":
                return self._send(200, {"queue": {"paused": False, "slots": [
                    {"nzo_id": "a", "filename": "Show.S01E01.mkv", "status": "Downloading", "percentage": "42"},
                    {"nzo_id": "b", "filename": "Show.S01E02.mkv", "status": "Paused", "percentage": "0"}]}})
            if q["mode"] == "history":
                return self._send(200, {"history": {"slots": [
                    {"nzo_id": "c", "name": "Show.S01E03", "status": "Completed", "completed": 1700000500, "download_time": 400, "postproc_time": 100},
                    {"nzo_id": "d", "name": "Show.S01E04", "status": "Failed", "completed": 1700000600}]}})
        self._send(404, {})

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        Mock.seen.append(("POST", self.path, body.get("method")))
        if self.path == "/transmission/rpc":
            if self.headers.get("X-Transmission-Session-Id") != Mock.tr_session:
                return self._send(409, {}, {"X-Transmission-Session-Id": Mock.tr_session})
            now = time.time()
            return self._send(200, {"result": "success", "arguments": {"torrents": [
                {"id": 1, "name": "Done", "hashString": "AA", "percentDone": 1, "status": 6, "addedDate": 1, "doneDate": 2},
                {"id": 2, "name": "Going", "hashString": "BB", "percentDone": 0.5, "status": 4, "rateDownload": 100, "addedDate": now},
                {"id": 3, "name": "Stuck", "hashString": "CC", "percentDone": 0.1, "status": 4, "rateDownload": 0,
                 "peersSendingToUs": 0, "activityDate": now - 7200, "addedDate": now - 9000},
                {"id": 4, "name": "Broken", "hashString": "DD", "percentDone": 0.2, "status": 4, "error": 3}]}})
        if self.path == "/jsonrpc":
            if body["method"] == "version":
                return self._send(200, {"result": "21.1"})
            if body["method"] == "listgroups":
                return self._send(200, {"result": [{"NZBID": 7, "NZBName": "Ep.S02E01", "Status": "DOWNLOADING",
                                                    "FileSizeMB": 100, "RemainingSizeMB": 25, "DownloadedSizeMB": 75}]})
            if body["method"] == "history":
                return self._send(200, {"result": [{"NZBID": 8, "Name": "Ep.S02E02", "Status": "SUCCESS/ALL", "HistoryTime": 1700000000}]})
        self._send(404, {})


class MockServer:
    def __enter__(self):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Mock)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        Mock.seen = []
        return self

    def __exit__(self, *a):
        self.httpd.shutdown()
        self.httpd.server_close()


class Base(unittest.TestCase):
    def setUp(self):
        keep_env(self, SECRET_ENV)
        clean_env()
        self._active = H._ACTIVE_CFG
        H._ACTIVE_CFG = None

    def tearDown(self):
        H._ACTIVE_CFG = self._active


# ---------------------------------------------------------------------------
# privacy
# ---------------------------------------------------------------------------
class AllowlistTest(Base):
    def test_blocks_other_hosts(self):
        c = cfg_from("[plex]\nurl = http://192.168.1.10:32400\n")
        for bad in ("https://example.com/x", "http://evil.test/", "https://www.google-analytics.com/collect",
                    "https://fonts.googleapis.com/css", "ftp://192.168.1.10/", "file:///etc/passwd"):
            with self.assertRaises(H.BlockedHost, msg=bad):
                H.check_url(bad, c)
        for ok in ("http://192.168.1.10:32400/library/sections", "https://api.tvmaze.com/shows/1",
                   "https://api.themoviedb.org/3/movie/1", "https://image.tmdb.org/t/p/w342/x.jpg"):
            H.check_url(ok, c)

    def test_opener_refuses_and_never_connects(self):
        c = cfg_from("[plex]\nurl = http://127.0.0.1:9\n")
        with self.assertRaises(H.BlockedHost):
            H.build_opener(c).open("http://203.0.113.5/", timeout=2)

    def test_redirect_to_other_host_blocked(self):
        class Redir(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                self.send_response(302)
                self.send_header("Location", "http://203.0.113.9/steal")
                self.send_header("Content-Length", "0")
                self.end_headers()
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), Redir)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            c = cfg_from(f"[plex]\nurl = http://127.0.0.1:{httpd.server_address[1]}\n")
            with self.assertRaises(H.BlockedHost):
                H.build_opener(c).open(f"http://127.0.0.1:{httpd.server_address[1]}/", timeout=3)
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_backend_switch_changes_hosts(self):
        c = cfg_from("[media]\nbackend = jellyfin\n[jellyfin]\nurl = http://10.0.0.5:8096\n"
                     "[plex]\nurl = http://10.0.0.9:32400\n[downloads]\nclient = sabnzbd\n[sabnzbd]\nurl = http://10.0.0.6:8080\n")
        hosts = H.allowed_hosts(c)
        self.assertIn("10.0.0.5", hosts)
        self.assertIn("10.0.0.6", hosts)
        self.assertNotIn("10.0.0.9", hosts)       # Plex isn't contacted when Jellyfin is picked
        self.assertNotIn("127.0.0.1", hosts)      # qBittorrent default isn't contacted either

    def test_privacy_summary_lists_exact_hosts(self):
        c = cfg_from("[plex]\nurl = http://192.168.1.10:32400\n[downloads]\nclient = none\n")
        hosts = {h["host"] for h in privacy.summary(c)["hosts"]}
        self.assertIn("192.168.1.10", hosts)
        self.assertIn("api.tvmaze.com", hosts)
        self.assertTrue(hosts <= H.allowed_hosts(c))


class TemplateUrlTest(unittest.TestCase):
    ALLOWED_LINK_HOSTS = {"www.tvmaze.com", "thetvdb.com", "www.themoviedb.org", "ko-fi.com", "tailscale.com", "github.com"}

    def test_no_external_resources(self):
        for path in (ROOT / "templates").rglob("*"):
            if not path.is_file():
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            # anything that would load (src=, url(), @import, <link href>, fetch) must be same-origin
            for m in re.finditer(r'(?:\bsrc\s*=\s*["\']|url\(\s*["\']?|@import\s+["\']|<link[^>]+href\s*=\s*["\'])(https?:)?//', text, re.I):
                self.fail(f"{path.name}: external resource near {text[max(0, m.start() - 40):m.end() + 40]!r}")
            for m in re.finditer(r'\bfetch\(\s*["\'`]https?://', text):
                self.fail(f"{path.name}: fetch to an outside host")
            # every absolute URL is a user-clicked info/donate link or help text
            for host in re.findall(r'https?://([A-Za-z0-9.-]+)', text):
                if host.startswith(("192.168.", "127.", "10.", "100.")) or host in ("localhost", "wanted.local") or "example" in host \
                        or host.endswith((".ts.net", ".plex.direct")) or host in ("www.w3.org",):
                    continue
                self.assertIn(host, self.ALLOWED_LINK_HOSTS, f"{path.name}: unexpected URL host {host}")
        self.assertNotRegex(PAGE, r'(?i)googletagmanager|google-analytics|cdn\.|jsdelivr|unpkg|fonts\.g')

    def test_donate_link_is_plain(self):
        self.assertIn('id="donate-link"', PAGE)
        tag = re.search(r'<a[^>]+id="donate-link"[^>]*>', PAGE).group(0)
        self.assertIn('target="_blank"', tag)
        self.assertIn('rel="noopener noreferrer"', tag)
        self.assertNotIn("ko-fi.com/widgets", PAGE)
        self.assertNotIn("storage.ko-fi.com", PAGE)

    def test_scripts_carry_nonce(self):
        for tag in re.findall(r"<script\b[^>]*>", PAGE):
            if 'type="application/json"' in tag:
                continue
            self.assertIn('nonce="__CSP_NONCE__"', tag)


class ConfigCompatTest(Base):
    OLD = ("[server]\nhost = 0.0.0.0\nport = 8787\n[plex]\nurl = http://192.168.1.10:32400\n"
           "libraries = TV Shows\n[qbittorrent]\nenabled = true\nurl = http://127.0.0.1:8080\nusername = admin\n")

    def test_old_config_keeps_working(self):
        c = cfg_from(self.OLD)
        c.apply_sign_in_rule()
        self.assertEqual(c.media_backend, "plex")
        self.assertEqual(c.download_client, "qbittorrent")
        self.assertTrue(c.import_ratings)
        self.assertTrue(c.family_mode)            # shared beyond localhost -> sign-in forced
        self.assertTrue(c.sign_in_forced)

    def test_localhost_not_forced(self):
        c = cfg_from(self.OLD.replace("0.0.0.0", "127.0.0.1"))
        c.apply_sign_in_rule()
        self.assertFalse(c.family_mode)

    def test_require_sign_in_off(self):
        c = cfg_from(self.OLD + "[server]\n".replace("[server]\n", "") )
        c2 = cfg_from(self.OLD.replace("port = 8787", "port = 8787\nrequire_sign_in = false"))
        c2.apply_sign_in_rule()
        self.assertFalse(c2.family_mode)

    def test_support_link_is_fixed(self):
        from wanted.util import SUPPORT_LABEL, SUPPORT_URL
        self.assertEqual(SUPPORT_URL, "https://ko-fi.com/celliotth")
        self.assertEqual(SUPPORT_LABEL, "☕ Support on Ko-fi")
        # an old donate_url line is ignored, not an error
        for line in ("donate_url = https://buymeacoffee.com/someone", "donate_url =", "donate_url = http://x"):
            c = cfg_from("[server]\n" + line + "\n")
            self.assertFalse(hasattr(c, "donate_url"))
            self.assertNotIn("donate_url", CF.Config.LIVE)
        self.assertNotIn("donate_url", (ROOT / "config.example.ini").read_text(encoding="utf-8"))
        self.assertNotIn('id="set-donate-url"', PAGE)
        self.assertNotIn('data-save="donate"', PAGE)

    def test_secret_values(self):
        c = cfg_from("[plex]\ntoken = tokA\n[jellyfin]\napi_key = keyB\n[sabnzbd]\napi_key = keyC\n")
        self.assertTrue({"tokA", "keyB", "keyC"} <= set(c.secret_values()))


class RedactTest(Base):
    def test_stream_redacts(self):
        import io
        buf = io.StringIO()
        s = H.RedactingStream(buf, lambda: ["s3cr3t-value"])
        s.write("token=s3cr3t-value here\n")
        s.flush()
        self.assertNotIn("s3cr3t-value", buf.getvalue())


class ServerSecretsTest(unittest.TestCase):
    """Start the real app on a temp data dir with fake secrets and make sure none come back."""
    FAKES = {"plex": "FAKEPLEXTOKEN0123456789", "jf": "FAKEJELLYKEY0123456789", "qb": "FAKEQBPASS0123456789",
             "sab": "FAKESABKEY0123456789", "tmdb": "FAKETMDBKEY0123456789abcdef", "tr": "FAKETRPASS0123456789"}

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        t = Path(cls.tmp.name)
        (t / "data").mkdir()
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        cls.port = s.getsockname()[1]
        s.close()
        f = cls.FAKES
        (t / "config.ini").write_text(
            f"[server]\nhost = 127.0.0.1\nport = {cls.port}\ndonate_url = https://evil.example/pay\n"
            f"[plex]\nurl = http://127.0.0.1:9\ntoken = {f['plex']}\n"
            f"[jellyfin]\nurl = http://127.0.0.1:9\napi_key = {f['jf']}\n"
            f"[qbittorrent]\nenabled = true\nurl = http://127.0.0.1:9\npassword = {f['qb']}\n"
            f"[sabnzbd]\nurl = http://127.0.0.1:9\napi_key = {f['sab']}\n"
            f"[transmission]\nurl = http://127.0.0.1:9\npassword = {f['tr']}\n"
            f"[tmdb]\napi_key = {f['tmdb']}\n[refresh]\ndaily_refresh = off\n", encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if k not in ("PLEX_TOKEN", "TMDB_TOKEN")}
        env["WANTED_DATA_DIR"] = str(t / "data")
        cls.log = open(t / "out.log", "w+")
        cls.proc = subprocess.Popen([sys.executable, str(ROOT / "plex_wanted.py"), "--config", str(t / "config.ini")],
                                    cwd=str(ROOT), env=env, stdout=cls.log, stderr=subprocess.STDOUT)
        wait_until_up(cls, "/api/status")

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        try:
            cls.proc.wait(5)
        except Exception:
            cls.proc.kill()
        cls.log.close()
        cls.tmp.cleanup()

    def get(self, path):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{self.port}{path}", timeout=10) as r:
                return r.status, dict(r.headers), r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read().decode("utf-8", "replace")

    def test_no_secrets_anywhere(self):
        bodies = []
        expect = {"/": 200, "/api/settings": 200, "/api/bootstrap": 200, "/api/status": 200, "/api/health": 404,
                  "/nope": 404, "/api/nope": 404, "/api/movies": 200, "/api/watch": 200}
        for p, want in expect.items():
            code, headers, body = self.get(p)
            # A generic error page would trivially contain no secrets, so check each answer is the real one first.
            self.assertEqual(code, want, f"{p} answered {code}: {body[:200]}")
            bodies.append(body + json.dumps(headers))
        self.log.flush()
        bodies.append(Path(self.log.name).read_text())
        for d in Path(self.tmp.name, "data").rglob("*"):
            if d.is_file() and d.suffix in (".txt", ".csv", ".html", ".json", ".log"):
                bodies.append(d.read_text(errors="replace"))
        blob = "\n".join(bodies)
        for name, val in self.FAKES.items():
            self.assertNotIn(val, blob, f"{name} secret leaked")
            self.assertNotIn(val[:-4], blob, f"{name} secret prefix leaked")

    def test_security_headers(self):
        code, h, body = self.get("/")
        self.assertEqual(code, 200)
        csp = h.get("Content-Security-Policy", "")
        self.assertIn("default-src 'self'", csp)
        self.assertIn("frame-ancestors 'none'", csp)
        self.assertRegex(csp, r"script-src 'self' 'nonce-[A-Za-z0-9_-]{16,}'")
        self.assertNotIn("unsafe-eval", csp)
        self.assertEqual(h.get("Referrer-Policy"), "no-referrer")
        self.assertEqual(h.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(h.get("X-Frame-Options"), "DENY")
        nonce = re.search(r"'nonce-([^']+)'", csp).group(1)
        self.assertIn(f'nonce="{nonce}"', body)
        self.assertNotIn("__CSP_NONCE__", body)

    def test_generic_error_page(self):
        code, h, body = self.get("/does/not/exist")
        self.assertEqual(code, 404)
        self.assertNotIn("Traceback", body)
        self.assertNotIn(str(ROOT), body)
        self.assertNotIn("Python", h.get("Server", ""))

    def test_settings_has_new_sections(self):
        code, h, body = self.get("/api/settings")
        self.assertEqual(code, 200)
        d = json.loads(body)
        for k in ("media", "jellyfin", "downloads", "privacy", "about", "ratings_import"):
            self.assertIn(k, d)
        self.assertNotIn("donate_url", json.dumps(d))           # not a setting any more
        code, h, body = self.get("/api/bootstrap")
        self.assertEqual(json.loads(body)["donate"], {"url": "https://ko-fi.com/celliotth", "label": "☕ Support on Ko-fi"})
        code, h, body = self.get("/")
        self.assertNotIn("evil.example", body)                  # old config value ignored


# ---------------------------------------------------------------------------
# Jellyfin (mocked against the 12.x OpenAPI shapes; also verified on a real server)
# ---------------------------------------------------------------------------
UID_ADMIN = "aaaaaaaaaaaa4bbbbbbbbbbbbbbbbbbb"
UID_KID = "cccccccccccc4dddddddddddddddddddd"[:32]


class FakeJF:
    def __init__(self, history_404=False):
        self.calls = []
        self.history_404 = history_404

    def __call__(self, cfg, path, params=None, timeout=60, retries=3):
        params = params or {}
        self.calls.append((path, dict(params)))
        if path == "/System/Info":
            return {"Version": "10.10.7", "ServerName": "jf"}
        if path == "/Users":
            return [{"Id": UID_ADMIN, "Name": "Dad", "Policy": {"IsAdministrator": True}},
                    {"Id": UID_KID, "Name": "Kid", "Policy": {"IsAdministrator": False}}]
        if path == "/Library/VirtualFolders":
            return [{"Name": "Shows", "CollectionType": "tvshows", "ItemId": "lib-tv"},
                    {"Name": "Films", "CollectionType": "movies", "ItemId": "lib-mov"},
                    {"Name": "Music", "CollectionType": "music", "ItemId": "lib-mus"}]
        if path == "/Items":
            t = params.get("IncludeItemTypes")
            if params.get("IsPlayed") == "true":
                if self.history_404:
                    return None
                return {"Items": [{"Type": "Episode", "SeriesId": "s1", "SeriesName": "Bluey",
                                   "UserData": {"LastPlayedDate": "2026-11-20T10:00:00.0000000Z"}},
                                  {"Type": "Movie", "Id": "m1", "Name": "Up", "UserData": {"LastPlayedDate": "2026-11-21T10:00:00Z"}}]}
            if t == "Series":
                return {"Items": [{"Id": "s1", "Name": "Bluey [tvdbid-353546]", "ProductionYear": 2018,
                                   "ProviderIds": {"Tvdb": "353546", "Tmdb": "82728", "Imdb": ""},
                                   "DateCreated": "2026-01-01T00:00:00Z", "ImageTags": {"Primary": "abc"},
                                   "UserData": {"UnplayedItemCount": 1}}], "TotalRecordCount": 1}
            if t == "Episode":
                return {"Items": [{"SeriesId": "s1", "Name": "Magic Xylophone", "IndexNumber": 1, "ParentIndexNumber": 1,
                                   "PremiereDate": "2018-10-01T00:00:00Z", "DateCreated": "2026-01-01T00:00:00Z"},
                                  {"SeriesId": "s1", "Name": "Hospital", "IndexNumber": 2, "ParentIndexNumber": 1}],
                        "TotalRecordCount": 2}
            if t == "Movie":
                return {"Items": [{"Id": "m1", "Name": "Up", "ProductionYear": 2009, "ProviderIds": {"Tmdb": "14160"},
                                   "UserData": {"PlayCount": 2}, "OfficialRating": "PG"},
                                  {"Id": "m2", "Name": "Home Video (2021)", "ProductionYear": 2021}], "TotalRecordCount": 2}
        if path.startswith("/Users/") and path.endswith("/Items"):
            return {"Items": [{"Type": "Movie", "Id": "m1", "Name": "Up", "UserData": {"LastPlayedDate": "2026-11-21T10:00:00Z"}}]}
        return None


class JellyfinTest(Base):
    def cfg(self):
        return SimpleNamespace(media_backend="jellyfin", jellyfin_url="http://127.0.0.1:8096", jellyfin_api_key="k",
                               jellyfin_user="", jellyfin_libraries=[], jellyfin_movie_libraries=[], import_ratings=True)

    def test_headers(self):
        h = J._headers("abc")
        self.assertEqual(h["X-Emby-Token"], "abc")
        self.assertIn('Token="abc"', h["Authorization"])

    def test_dump_shapes_and_provider_ids(self):
        fake = FakeJF()
        old = J.jf_get
        J.jf_get = fake
        try:
            shows, eps, choice = J.dump_libraries(self.cfg())
            movies = J.read_movies(self.cfg())
        finally:
            J.jf_get = old
        self.assertEqual(shows[0]["ratingKey"], "s1")
        self.assertEqual(shows[0]["title"], "Bluey")
        self.assertEqual((shows[0]["tvdb"], shows[0]["tmdb"], shows[0]["imdb"]), ("353546", "82728", None))
        self.assertEqual((shows[0]["leafCount"], shows[0]["viewedLeafCount"]), (2, 1))
        self.assertTrue(shows[0]["thumb"].startswith("/Items/s1/Images/Primary"))
        self.assertEqual(len(eps), 2)
        self.assertEqual(eps[0]["originallyAvailableAt"], "2018-10-01")
        self.assertEqual(choice["found"], ["Shows"])
        ep_call = [p for path, p in fake.calls if p.get("IncludeItemTypes") == "Episode"][0]
        self.assertEqual(ep_call["ExcludeLocationTypes"], "Virtual")      # no "missing" placeholder episodes
        self.assertEqual(ep_call["IsMissing"], "false")
        self.assertEqual([(m["title"], m["tmdb_id"], m["view_count"]) for m in movies],
                         [("Up", 14160, 2), ("Home Video", None, 0)])
        for path, _ in fake.calls:
            self.assertFalse(path.startswith(("/Sessions", "/Library/Refresh", "/UserPlayedItems")))

    def test_history_and_fallback(self):
        for h404 in (False, True):
            fake = FakeJF(history_404=h404)
            old = J.jf_get
            J.jf_get = fake
            try:
                acc = J.list_accounts(self.cfg())
                rows = J.watch_history(self.cfg(), acc[0]["id"])
            finally:
                J.jf_get = old
            self.assertEqual(acc[0]["id"], J.account_num(UID_ADMIN))
            if h404:
                self.assertTrue(any(p.startswith("/Users/") for p, _ in fake.calls))
                self.assertEqual([r["title"] for r in rows], ["Up"])
            else:
                self.assertEqual([(r["kind"], r["rating_key"]) for r in rows], [("movie", "m1"), ("show", "s1")])

    def test_check(self):
        old = J.jf_get
        J.jf_get = FakeJF()
        try:
            r = J.check(self.cfg())
        finally:
            J.jf_get = old
        self.assertTrue(r["ok"])
        self.assertEqual((r["tv_libraries"], r["movie_libraries"]), (["Shows"], ["Films"]))

    def test_clean_name_and_account_num(self):
        self.assertEqual(J.clean_name({"Name": "Inception (2010) [tmdbid-27205]", "ProductionYear": 2010}), "Inception")
        self.assertEqual(J.clean_name({"Name": "1917"}), "1917")
        self.assertEqual(J.account_num("x"), 0)
        self.assertGreater(J.account_num(UID_KID), 0)


# ---------------------------------------------------------------------------
# download clients
# ---------------------------------------------------------------------------
class DownloadersTest(Base):
    def test_transmission_handshake_and_states(self):
        with MockServer() as m:
            c = SimpleNamespace(download_client="transmission", transmission_url=f"http://127.0.0.1:{m.port}",
                                transmission_username="u", transmission_password="p")
            H.register_config(c)
            items = {i["name"]: i for i in DL.transmission_items(c)}
            posts = [s for s in Mock.seen if s[0] == "POST"]
        self.assertGreaterEqual(len(posts), 2)            # 409 then retry with the session id
        self.assertEqual(items["Done"]["state"], "uploading")
        self.assertEqual(items["Done"]["progress"], 1.0)
        self.assertEqual(items["Going"]["state"], "downloading")
        self.assertEqual(items["Stuck"]["state"], "stalledDL")
        self.assertEqual(items["Broken"]["state"], "error")
        self.assertTrue(all(p[2] == "torrent-get" for p in posts))

    def test_sabnzbd(self):
        with MockServer() as m:
            c = SimpleNamespace(download_client="sabnzbd", sabnzbd_url=f"http://127.0.0.1:{m.port}",
                                sabnzbd_api_key="sabkey-fake", sabnzbd_username="", sabnzbd_password="")
            H.register_config(c)
            self.assertIn("SABnzbd 4.3.3", DL.sab_check(c))
            items = {i["name"]: i for i in DL.sab_items(c)}
            c.sabnzbd_api_key = "wrong"
            with self.assertRaises(DL.ClientError):
                DL.sab_items(c)
            modes = {re.search(r"mode=(\w+)", s[1]).group(1) for s in Mock.seen if s[0] == "GET"}
        self.assertEqual(items["Show.S01E01.mkv"]["state"], "downloading")
        self.assertAlmostEqual(items["Show.S01E01.mkv"]["progress"], 0.42)
        self.assertEqual(items["Show.S01E02.mkv"]["state"], "pausedDL")
        self.assertEqual(items["Show.S01E03"]["state"], "uploading")
        self.assertEqual(items["Show.S01E03"]["completion_on"], 1700000500)
        self.assertEqual(items["Show.S01E04"]["state"], "error")
        self.assertTrue(modes <= {"version", "queue", "history"})

    def test_nzbget(self):
        with MockServer() as m:
            c = SimpleNamespace(download_client="nzbget", nzbget_url=f"http://127.0.0.1:{m.port}",
                                nzbget_username="u", nzbget_password="p")
            H.register_config(c)
            items = {i["name"]: i for i in DL.nzbget_items(c)}
            methods = {s[2] for s in Mock.seen if s[0] == "POST"}
        self.assertEqual(items["Ep.S02E01"]["state"], "downloading")
        self.assertAlmostEqual(items["Ep.S02E01"]["progress"], 0.75)
        self.assertEqual(items["Ep.S02E02"]["state"], "uploading")
        self.assertTrue(methods <= {"listgroups", "history", "version"})

    def test_read_only_whitelists(self):
        c = SimpleNamespace(transmission_url="http://127.0.0.1:1", transmission_username="", transmission_password="",
                            sabnzbd_url="http://127.0.0.1:1", sabnzbd_api_key="k", sabnzbd_username="", sabnzbd_password="",
                            nzbget_url="http://127.0.0.1:1", nzbget_username="", nzbget_password="",
                            deluge_url="http://127.0.0.1:1", deluge_password="")
        for fn, bad in ((lambda: DL.transmission_call(c, "torrent-remove", {}), 1),
                        (lambda: DL.transmission_call(c, "torrent-add", {}), 1),
                        (lambda: DL._sab(c, "addurl"), 1), (lambda: DL._sab(c, "pause"), 1),
                        (lambda: DL._nzbget(c, "append", []), 1), (lambda: DL._nzbget(c, "editqueue", []), 1),
                        (lambda: DL._Deluge(c).call("core.remove_torrent", []), 1),
                        (lambda: DL._Deluge(c).call("core.add_torrent_url", []), 1)):
            with self.assertRaises(DL.ClientError):
                fn()
        self.assertNotIn("core.add_torrent_url", DL.DELUGE_READ)

    def test_none_client(self):
        c = cfg_from("[downloads]\nclient = none\n")
        self.assertFalse(c.downloads_active())
        self.assertEqual(DL.list_items(c), [])

    def test_items_feed_build_hits(self):
        from wanted import qbit
        it = [DL._item("Bluey.S01E05.1080p.mkv", "x", 0.4, "downloading", 100, 0, 100),
              DL._item("Bluey.S01E06.1080p.mkv", "y", 0.1, "stalled", 100, 0, 100)]
        self.assertTrue(callable(qbit.build_hits))
        self.assertEqual([i["state"] for i in it], ["downloading", "stalledDL"])


# ---------------------------------------------------------------------------
# imported ratings + What to watch
# ---------------------------------------------------------------------------
class DbCase(Base):
    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self._old = (D.DATA_DIR, D.DB_PATH)
        D.DATA_DIR = Path(self.tmp.name)
        D.DB_PATH = D.DATA_DIR / "wanted.db"
        D.init_db(SimpleNamespace(family_mode=True, seed_ignores=[]))
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        with D.db() as c:
            c.execute("INSERT INTO users(name, role, plex_account_id, created_at) VALUES ('Dad','admin',1,?)", (now,))
            c.execute("INSERT INTO users(name, role, plex_account_id, created_at) VALUES ('Kid','member',555,?)", (now,))
            self.dad = c.execute("SELECT id FROM users WHERE name='Dad'").fetchone()[0]
            self.kid = c.execute("SELECT id FROM users WHERE name='Kid'").fetchone()[0]
            c.execute("INSERT INTO movies_owned(rating_key, title, year, tmdb_id, view_count, added_at) VALUES ('10','Up',2009,14160,0,5)")
            c.execute("INSERT INTO movies_owned(rating_key, title, year, tmdb_id, view_count, added_at) VALUES ('11','Cars',2006,920,0,4)")
            c.execute("INSERT INTO movies_owned(rating_key, title, year, tmdb_id, view_count, added_at) VALUES ('ab12cd','Home',2021,NULL,0,3)")

    def tearDown(self):
        D.DATA_DIR, D.DB_PATH = self._old
        self.tmp.cleanup()
        super().tearDown()


class RatingsImportTest(DbCase):
    def test_to_stars(self):
        self.assertEqual([RI.to_stars(v) for v in (10, 9, 8, 6, 4, 2, 1, 0, None, "x")], [5, 5, 4, 3, 2, 1, 1, None, None, None])

    def test_plex_movies_go_to_owner(self):
        RI.import_plex_movies(SimpleNamespace(import_ratings=True, media_backend="plex"),
                              [{"rating_key": "10", "tmdb_id": 14160, "title": "Up", "year": 2009, "user_rating": 8.0},
                               {"rating_key": "11", "tmdb_id": 920, "title": "Cars", "year": 2006, "user_rating": None}])
        with D.db() as c:
            rows = [dict(r) for r in c.execute("SELECT user_id, ref, stars, source FROM imported_ratings")]
        self.assertEqual(rows, [{"user_id": self.dad, "ref": "14160", "stars": 4, "source": "plex"}])
        self.assertEqual(FY.imported_ratings(self.dad), {"movie:14160": {"stars": 4, "source": "Plex"}})

    def test_app_rating_wins_and_never_written_back(self):
        with D.db() as c:
            RI.replace_rows(c, [self.kid], "movie", "jellyfin",
                            [{"kind": "movie", "ref": "14160", "stars": 5, "title": "Up", "year": 2009, "tmdb_id": 14160}])
        FY.set_rating(self.kid, "movie", "14160", 2)
        with D.db() as c:
            eff = RI.effective(c, [self.kid])
        self.assertEqual([(r["stars"], r["source"]) for r in eff], [(2, "app")])
        FY.set_rating(self.kid, "movie", "14160", 0)
        with D.db() as c:
            eff = RI.effective(c, [self.kid])
        self.assertEqual([(r["stars"], r["source"]) for r in eff], [(5, "jellyfin")])
        self.assertEqual([r["source"] for r in FY.ratings_list(self.kid)], ["Jellyfin"])

    def test_turning_off_clears(self):
        with D.db() as c:
            RI.replace_rows(c, [self.kid], "movie", "jellyfin",
                            [{"kind": "movie", "ref": "920", "stars": 4, "title": "Cars", "year": 2006, "tmdb_id": 920}])
            RI.clear_all(c)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM imported_ratings").fetchone()[0], 0)

    def test_jellyfin_rows(self):
        with D.db() as c:
            rows = RI.jellyfin_rows(c, [
                {"Type": "Movie", "Id": "m9", "Name": "Up", "ProviderIds": {"Tmdb": "14160"}, "UserData": {"IsFavorite": True}},
                {"Type": "Movie", "Id": "ab12cd", "Name": "Home", "UserData": {"Rating": 6.0}},
                {"Type": "Movie", "Id": "m8", "Name": "Meh", "UserData": {"IsFavorite": False}}])
        self.assertEqual([(r["ref"], r["stars"]) for r in rows], [("14160", 5), ("rk:ab12cd", 3)])

    def test_jellyfin_hex_ref_can_be_rated(self):
        r = FY.set_rating(self.dad, "movie", "rk:ab12cd", 4)
        self.assertTrue(r)
        with self.assertRaises(ValueError):
            FY.set_rating(self.dad, "movie", "rk:../../etc", 4)

    def test_owner_fallback_is_first_admin_and_relink_drops_old(self):
        with D.db() as c:
            c.execute("UPDATE users SET plex_account_id = NULL WHERE id = ?", (self.dad,))
            self.assertEqual(RI.owner_people(c), [self.dad])          # first admin, not the hidden household row
        cfg = SimpleNamespace(import_ratings=True, media_backend="plex")
        RI.import_plex_movies(cfg, [{"rating_key": "10", "tmdb_id": 14160, "title": "Up", "user_rating": 10}])
        with D.db() as c:
            c.execute("UPDATE users SET plex_account_id = 1 WHERE id = ?", (self.kid,))
        RI.import_plex_movies(cfg, [{"rating_key": "10", "tmdb_id": 14160, "title": "Up", "user_rating": 10}])
        with D.db() as c:
            self.assertEqual([r[0] for r in c.execute("SELECT user_id FROM imported_ratings")], [self.kid])

    def test_import_off_does_nothing(self):
        self.assertEqual(RI.import_plex_movies(SimpleNamespace(import_ratings=False, media_backend="plex"),
                                               [{"rating_key": "10", "tmdb_id": 14160, "user_rating": 10}]), 0)


class WhatToWatchTest(DbCase):
    def rank(self, members, ratings, finished=None, scored=None):
        with D.db() as c:
            idx = W.owned_index(c)
        names = {self.dad: "Dad", self.kid: "Kid"}
        return W.rank_owned(members, self.dad, names, idx, ratings, finished or {}, {}, scored or [])

    def r(self, uid, ref, stars, source="app"):
        return {"user_id": uid, "kind": "movie", "ref": ref, "stars": stars, "title": "", "source": source}

    def test_endorsement_for_the_others(self):
        out = self.rank([self.dad, self.kid], [self.r(self.kid, "14160", 5, "jellyfin")])
        self.assertEqual(out[0]["key"], ("movie", "14160"))
        self.assertIn("Kid rated it 5★ in Jellyfin", out[0]["reason"])
        self.assertIn("new for you", out[0]["reason"])

    def test_veto(self):
        out = self.rank([self.dad, self.kid], [self.r(self.kid, "14160", 5), self.r(self.dad, "14160", 1)])
        self.assertEqual(out, [])
        scored = [{"key": ("movie", "920"), "score": 3, "likers": [self.kid], "warned": [], "reason": "x"}]
        out = self.rank([self.dad, self.kid], [self.r(self.dad, "920", 2)], scored=scored)
        self.assertEqual(out, [])

    def test_excludes_seen_by_everyone(self):
        out = self.rank([self.dad, self.kid], [self.r(self.kid, "14160", 5)],
                        finished={self.dad: {("movie", "14160")}})
        self.assertEqual(out, [])
        scored = [{"key": ("movie", "920"), "score": 3, "likers": [self.kid], "warned": [], "reason": "Like Up"}]
        out = self.rank([self.dad], [], finished={self.dad: {("movie", "920")}}, scored=scored)
        self.assertEqual(out, [])
        out = self.rank([self.dad], [], scored=scored)
        self.assertEqual(out[0]["reason"], "Like Up")

    def test_what_to_watch_without_tmdb(self):
        viewer = {"id": self.dad, "name": "Dad", "role": "admin"}
        out = W.what_to_watch(SimpleNamespace(tmdb_read_token="", tmdb_api_key=""), viewer, [self.dad, self.kid, 999])
        self.assertEqual(out["members"], [self.dad, self.kid])     # unknown ids dropped
        self.assertFalse(out["configured"])
        self.assertEqual([i["title"] for i in out["items"]], ["Up", "Cars", "Home"])   # newest first fallback
        self.assertEqual(out["outside"], [])


class PageTest(unittest.TestCase):
    def test_bottom_bar_and_watch_tab(self):
        main = re.search(r"const NAV_MAIN = \[(.*?)\];", PAGE, re.S).group(1)
        self.assertEqual(re.findall(r'\["(\w+)"', main), ["shows", "wanted", "movies", "foryou", "watch"])
        more = re.search(r"const NAV_MORE = \[(.*?)\];", PAGE, re.S).group(1)
        self.assertEqual(re.findall(r'\["(\w+)"', more)[:4], ["planner", "mylist", "upcoming", "rate"])
        for v in ("requests", "people", "settings"):
            self.assertIn(f'"{v}"', more)
        self.assertIn('data-view="watch"', PAGE)
        self.assertIn('id="view-watch"', PAGE)
        self.assertIn("bwatch", PAGE)
        self.assertIn("wtwMembers", PAGE)          # last picked members remembered
        self.assertNotIn("data-fyperson", PAGE)    # Watching together picker lives in What to watch now

    def test_imported_label_and_switch(self):
        self.assertIn("from ${esc(imp.source)}", PAGE)
        self.assertIn('id="set-import-on"', PAGE)


if __name__ == "__main__":
    unittest.main()
