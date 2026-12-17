import tempfile
import unittest
from pathlib import Path
from unittest import mock

from wanted import db as D
from wanted import httputil, rssfeed

RSS = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>TorrentLeech.org</title>
<item><title>Dig 2026 S01E05 1080p WEB h264-ETHEL</title><pubDate>Fri, 04 Dec 2026 22:10:00 +0000</pubDate></item>
<item><title>Digman! S02 1080p AMZN WEB-DL DDP5 1 H 264-NTb</title><pubDate>Fri, 04 Dec 2026 21:00:00 +0000</pubDate></item>
<item><title>Some Movie 2025 1080p BluRay x264</title></item>
</channel></rss>"""

ATOM = b"""<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">
<entry><title>9-1-1 S09E07 720p HDTV x264</title><updated>2026-12-04T20:00:00Z</updated></entry></feed>"""


class ParseTest(unittest.TestCase):
    def test_rss_items(self):
        items = rssfeed.parse_feed(RSS)
        self.assertEqual([i["title"] for i in items][:2],
                         ["Dig 2026 S01E05 1080p WEB h264-ETHEL", "Digman! S02 1080p AMZN WEB-DL DDP5 1 H 264-NTb"])
        self.assertGreater(items[0]["pub"], 0)

    def test_atom_items(self):
        items = rssfeed.parse_feed(ATOM)
        self.assertEqual(items[0]["title"], "9-1-1 S09E07 720p HDTV x264")
        self.assertGreater(items[0]["pub"], 0)

    def test_refuses_entities(self):
        bomb = b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "aaaa">]><rss><channel><item><title>&a;</title></item></channel></rss>'
        with self.assertRaises(ValueError):
            rssfeed.parse_feed(bomb)


class AllowlistTest(unittest.TestCase):
    def test_feed_host_allowed_only_when_set(self):
        class C:
            media_backend = "none"
            download_client = "none"
            rss_feed_url = ""
        c = C()
        with mock.patch.object(httputil, "_ACTIVE_CFG", None):
            self.assertNotIn("rss.torrentleech.org", httputil.allowed_hosts(c))
            c.rss_feed_url = "https://rss.torrentleech.org/abcdef123456"
            self.assertIn("rss.torrentleech.org", httputil.allowed_hosts(c))
            httputil.check_url("https://rss.torrentleech.org/abcdef123456", c)
            with self.assertRaises(httputil.BlockedHost):
                httputil.check_url("https://www.torrentleech.org/download/1.torrent", c)

    def test_error_text_never_has_the_url(self):
        import urllib.error
        url = "https://rss.torrentleech.org/secretkey999"
        for e in (urllib.error.HTTPError(url, 403, "Forbidden", {}, None), urllib.error.URLError(url), ValueError("x")):
            self.assertNotIn("secretkey999", rssfeed.friendly_error(e))

    def test_feed_url_is_a_secret(self):
        from wanted.config import Config
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / "config.ini"
            p.write_text("[rss]\nfeed_url = https://rss.torrentleech.org/secretkey999\n", encoding="utf-8")
            c = Config(p)
            self.assertIn("https://rss.torrentleech.org/secretkey999", c.secret_values())
            self.assertIn("/secretkey999", c.secret_values())
            self.assertEqual(c.rss_minutes, 15)


class MatchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.p = mock.patch.object(D, "DB_PATH", Path(self.tmp.name) / "w.db")
        self.p.start()
        with D.db() as conn:
            conn.executescript("""
                CREATE TABLE shows (id INTEGER PRIMARY KEY, title TEXT, year INTEGER, in_plex INTEGER);
                CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
            """)
            conn.executemany("INSERT INTO shows VALUES (?,?,?,?)",
                             [(1, "Dig (2026)", 2026, 1), (2, "Digman!", 2023, 1), (3, "9-1-1", 2018, 1)])

    def tearDown(self):
        self.p.stop()
        self.tmp.cleanup()

    def test_in_rss_and_too_new(self):
        with D.db() as conn:
            rssfeed.store(conn, rssfeed.parse_feed(RSS))
            rssfeed.rebuild_hits(conn)
            hits = rssfeed.lookup(conn)
        self.assertIn("S01E05", rssfeed.hit_for(hits, 1, 1, 5)["title"])     # in the feed
        self.assertIsNone(rssfeed.hit_for(hits, 1, 1, 6))                     # too new
        self.assertIsNotNone(rssfeed.hit_for(hits, 2, 2, 4))                  # Digman! season pack covers S02E04
        self.assertIsNone(rssfeed.hit_for(hits, 1, 2, 1))                     # Digman! is never Dig

    def test_names_are_remembered_after_leaving_the_feed(self):
        with D.db() as conn:
            rssfeed.store(conn, rssfeed.parse_feed(RSS))
            rssfeed.store(conn, rssfeed.parse_feed(ATOM))   # newer feed no longer lists Dig
            rssfeed.rebuild_hits(conn)
            hits = rssfeed.lookup(conn)
        self.assertIsNotNone(rssfeed.hit_for(hits, 1, 1, 5))
        self.assertIsNotNone(rssfeed.hit_for(hits, 3, 9, 7))

    def test_poll_records_error_without_url(self):
        class C:
            rss_feed_url = "https://rss.torrentleech.org/secretkey999"
            rss_minutes = 15
        import urllib.error
        with mock.patch.object(rssfeed, "fetch", side_effect=urllib.error.URLError("down")):
            st = rssfeed.poll(C())
        self.assertTrue(st["error"])
        self.assertNotIn("secretkey999", st["error"])

    def test_poll_ok(self):
        class C:
            rss_feed_url = "https://rss.torrentleech.org/secretkey999"
            rss_minutes = 15
        with mock.patch.object(rssfeed, "fetch", return_value=rssfeed.parse_feed(RSS)):
            st = rssfeed.poll(C())
        self.assertEqual(st["error"], "")
        self.assertEqual(st["items"], 3)
        self.assertGreaterEqual(st["matched"], 2)

    def test_switch_with_failed_cleanup_never_keeps_old_feed_names(self):
        """Feed A's names were saved before ownership was tracked. Switching to feed B saves B,
        then the cleanup fails: the next poll of B must still start fresh."""
        class A:
            rss_feed_url = "https://rss.example/feedA"
            rss_minutes = 15

        class B:
            rss_feed_url = "https://rss.example/feedB"
            rss_minutes = 15
        with D.db() as conn:
            rssfeed.ensure_tables(conn)
            rssfeed.store(conn, rssfeed.parse_feed(RSS))     # feed A's history, no owner recorded
            self.assertEqual(D.meta_get(conn, "rss_history_for", ""), "")
        with mock.patch.object(rssfeed, "_forget", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                rssfeed.replace_feed(lambda: None, old_url=A.rss_feed_url)
        with D.db() as conn:
            self.assertEqual(D.meta_get(conn, "rss_history_for", ""), rssfeed._url_id(A.rss_feed_url))
        with mock.patch.object(rssfeed, "fetch", return_value=rssfeed.parse_feed(ATOM)):
            rssfeed.poll(B())
        with D.db() as conn:
            titles = [r[0] for r in conn.execute("SELECT title FROM rss_seen")]
            self.assertEqual(D.meta_get(conn, "rss_history_for", ""), rssfeed._feed_id(B()))
        self.assertTrue(titles)
        self.assertFalse([t for t in titles if "Dig" in t])


if __name__ == "__main__":
    unittest.main()
