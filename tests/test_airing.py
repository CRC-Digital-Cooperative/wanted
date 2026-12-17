import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import wanted.db as D
from wanted import refresh as R


class AiringTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old = (D.DATA_DIR, D.DB_PATH)
        D.DATA_DIR = Path(self.tmp.name)
        D.DB_PATH = D.DATA_DIR / "wanted.db"
        D.init_db(SimpleNamespace(family_mode=False, seed_ignores=[]))

    def tearDown(self):
        D.DATA_DIR, D.DB_PATH = self._old
        self.tmp.cleanup()

    def test_recent_and_coming_columns(self):
        today = date(2026, 11, 29)
        day = lambda n: (today + timedelta(days=n)).isoformat()
        with D.db() as conn:
            hid = D.household_uid(conn)
            sid = conn.execute("INSERT INTO shows (title, plex_rating_key, in_plex, tvmaze_id) VALUES ('NCIS: Origins', '1', 1, 73811)").lastrowid
            conn.execute("INSERT INTO picks (user_id, show_id, track) VALUES (?,?,1)", (hid, sid))
            for ep, d in ((1, -1), (2, -2), (3, -3), (4, -4), (5, -8), (6, 0), (7, 6), (8, 7)):
                conn.execute("INSERT INTO upcoming (show_id, season, episode, name, airdate) VALUES (?,3,?,?,?)", (sid, ep, f"E{ep}", day(d)))
            conn.execute("INSERT INTO owned (show_id, season, episode, title, airdate) VALUES (?,3,1,'E1',?)", (sid, day(-1)))
            conn.execute("INSERT INTO wanted (show_id, season, episode, name, airdate, downloaded) VALUES (?,3,2,'E2',?,1)", (sid, day(-2)))
            conn.execute("INSERT INTO wanted (show_id, season, episode, name, airdate, downloaded) VALUES (?,3,3,'E3',?,0)", (sid, day(-3)))
            conn.execute("INSERT INTO ignores (user_id, show_id, title, season, episode) VALUES (1,?,'NCIS: Origins',3,4)", (sid,))
            rec = R.recent_payload(conn, today=today)
            up = R.upcoming_payload(conn, today=today)
        self.assertEqual([(r["episode"], r["status"]) for r in rec],
                         [(1, "in_plex"), (2, "downloaded"), (3, "missing"), (4, "ignored")])  # yesterday first; 8 days ago left out
        self.assertEqual([r["episode"] for r in up], [6, 7])   # today .. +6 only


if __name__ == "__main__":
    unittest.main()
