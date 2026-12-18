"""Fixes from CodeRabbit's last pass on the fix PR."""
import configparser
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import wanted.db as D
import wanted.refresh as R
from wanted import configwrite, qbit, showlink, streaming
from wanted.httputil import BlockedHost


class DbCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old = (D.DATA_DIR, D.DB_PATH, R.DATA_DIR)
        D.DATA_DIR = Path(self.tmp.name)
        D.DB_PATH = D.DATA_DIR / "wanted.db"
        R.DATA_DIR = D.DATA_DIR
        D.init_db(SimpleNamespace(family_mode=False, seed_ignores=[]))

    def tearDown(self):
        D.DATA_DIR, D.DB_PATH, R.DATA_DIR = self._old
        self.tmp.cleanup()


class IndentedConfigTest(unittest.TestCase):
    def test_sibling_key_survives_and_indent_is_kept(self):
        text = "[plex]\n  url = http://old\n  token = SECRET\n"
        out = configwrite.apply_updates(text, {"plex": {"url": "http://new"}})
        c = configparser.ConfigParser(interpolation=None)
        c.read_string(out)
        self.assertEqual(dict(c["plex"]), {"url": "http://new", "token": "SECRET"})

    def test_deeper_continuation_lines_still_go(self):
        out = configwrite.apply_updates("[plex]\nurl = http://old\n  more\ntoken = T\n", {"plex": {"url": "http://new"}})
        self.assertEqual(out, "[plex]\nurl = http://new\ntoken = T\n")


class OwnedCopiesTest(DbCase):
    def test_copy_without_metadata_borrows_it(self):
        with D.db() as conn:
            sid = conn.execute("INSERT INTO shows (title, in_plex) VALUES ('Two Libraries', 1)").lastrowid
            conn.execute("INSERT INTO owned (show_id, season, episode, title, airdate) VALUES (?, 1, 2, '', '')", (sid,))
            conn.execute("INSERT INTO owned (show_id, season, episode, title, airdate) VALUES (?, 1, 2, 'Target', '2026-12-01')", (sid,))
            show = conn.execute("SELECT * FROM shows WHERE id = ?", (sid,)).fetchone()
            rows = showlink.owned_rows_for(conn, show)
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["title"], rows[0]["airdate"]), ("Target", "2026-12-01"))


class UndoOneOfTwoTest(DbCase):
    def test_only_e01_ignored_and_e02_owned_same_day(self):
        cfg = SimpleNamespace(years=5, days=14, tmdb_country="US")
        with D.db() as conn:
            sid = conn.execute("INSERT INTO shows (title, in_plex) VALUES ('Double Bill', 1)").lastrowid
            conn.execute("INSERT INTO picks (user_id, show_id, track) VALUES (?, ?, 1)", (D.household_uid(conn), sid))
            conn.execute("INSERT INTO wanted (show_id, season, episode, name, airdate) VALUES (?, 1, 1, 'One', '2020-01-01')", (sid,))
            conn.execute("INSERT INTO owned (show_id, season, episode, title, airdate) VALUES (?, 1, 2, 'Two', '2020-01-01')", (sid,))
        res = R.add_ignores_batch(cfg, [{"show_id": sid, "season": 1, "episode": 1}])
        self.assertEqual(R.undo_ignores_batch(cfg, res["undo"])["restored"], 1)


class BlockedFileListTest(unittest.TestCase):
    def test_blocked_redirect_keeps_the_stale_list(self):
        h = "a" * 40
        with tempfile.TemporaryDirectory() as d:
            cache = Path(d) / "files.json"
            cache.write_text(json.dumps({h: {"names": ["Show.S01E01.mkv"], "t": time.time() - 30 * 86400,
                                             "src": "http://qbit"}}))
            opener = mock.Mock()
            opener.open.side_effect = BlockedHost("elsewhere")
            out = qbit.fetch_file_lists(SimpleNamespace(qbit_url="http://qbit"),
                                        [{"hash": h, "name": "Show S01 1080p WEB"}], opener=opener, cache_path=cache)
        self.assertEqual(out[h], ["Show.S01E01.mkv"])


class RecoveredTvmazeIdTest(DbCase):
    def test_existing_tvmaze_entry_is_used(self):
        with D.db() as conn:
            a = conn.execute("INSERT INTO my_titles (kind, tmdb_id, title, added_by, added_at) VALUES ('show', 5, '', 1, 0)").lastrowid
            b = conn.execute("INSERT INTO my_titles (kind, tvmaze_id, title, added_by, added_at) VALUES ('show', 77, 'X', 1, 0)").lastrowid
        tv = SimpleNamespace(show=lambda i: {"name": "X"},
                             episodes=lambda i: [{"season": 1, "number": 1, "name": "Pilot", "airdate": "2020-01-01"}])
        with mock.patch("wanted.tmdb.configured", return_value=False):
            got = streaming.add_title(SimpleNamespace(), tv, None, "show", 1, tmdb_id=5, tvmaze_id=77)
        self.assertEqual(got, b)
        with D.db() as conn:
            self.assertIsNone(conn.execute("SELECT tvmaze_id FROM my_titles WHERE id = ?", (a,)).fetchone()[0])
            self.assertTrue(conn.execute("SELECT 1 FROM my_episodes WHERE my_id = ?", (b,)).fetchone())


class ApprovalUndoRowsTest(DbCase):
    def test_unrelated_mark_cleared_meanwhile_is_not_saved(self):
        from wanted import family
        with D.db() as conn:
            req = conn.execute("INSERT INTO requests (tvmaze_id, title, requested_by, status, created_at)"
                               " VALUES (10, 'A', 2, 'pending', 'x')").lastrowid
            conn.execute("INSERT INTO dontcare (key, tvmaze_id, title, created_at) VALUES ('tvmaze:10', 10, 'A', 'x')")
            conn.execute("INSERT INTO dontcare (key, tvmaze_id, title, created_at) VALUES ('tvmaze:20', 20, 'B', 'x')")

        def add(cfg, tv, tid, uid, track=True):
            with D.db() as conn:   # tracking A clears A's mark; meanwhile another admin clears B's
                conn.execute("DELETE FROM dontcare")
                return conn.execute("INSERT INTO shows (title, tvmaze_id, in_plex) VALUES ('A', 10, 0)").lastrowid
        with mock.patch.object(R, "add_tvmaze_show", side_effect=add):
            family.approve_request(req, 1, SimpleNamespace(), None)
        with D.db() as conn:
            saved = [json.loads(r["value"]) for r in conn.execute("SELECT value FROM meta WHERE key LIKE 'req_dontcare:10:%'")]
        self.assertEqual([[d["key"] for d in rows] for rows in saved], [["tvmaze:10"]])


    def test_undo_keeps_a_decline_made_meanwhile(self):
        from wanted import family
        with D.db() as conn:
            sid = conn.execute("INSERT INTO shows (title, tvmaze_id, in_plex) VALUES ('A', 10, 0)").lastrowid
            req = conn.execute("INSERT INTO requests (tvmaze_id, show_id, title, requested_by, status, created_at,"
                               " decided_by, decided_at, prev_track) VALUES (10, ?, 'A', 2, 'approved', 'x', 1, 't1', 0)",
                               (sid,)).lastrowid

        def untrack(cfg, tv, show_id, track, uid):
            with D.db() as conn:   # another admin declines while the library is being changed
                conn.execute("UPDATE requests SET status = 'declined', decided_at = 't2' WHERE id = ?", (req,))
        with mock.patch.object(R, "set_track", side_effect=untrack):
            out = family.undo_request(req, SimpleNamespace(), None)
        self.assertEqual(out["status"], "declined")


if __name__ == "__main__":
    unittest.main()
