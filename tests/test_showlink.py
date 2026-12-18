"""A show added from TVmaze before it reached Plex must link to the Plex show.

Real case: Dig (Peacock, premiered 2026-11-23, all 10 episodes). It was tracked
from TVmaze first; Plex added "Dig (2026)" two days later. Wanted kept the
TVmaze row separate and listed S01E01-E10 as missing even though Plex had them.
"""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import wanted.db as D
from wanted import refresh as R, showlink

DIG_EPS = [{"season": 1, "number": n, "name": f"Ep {n}", "airdate": "2026-11-23"} for n in range(1, 11)]
PLEX_DIG = {"ratingKey": "49854", "title": "Dig (2026)", "year": 2026, "library": "TV Shows", "addedAt": 1795618431,
            "leafCount": 10, "imdb": "tt36843594", "tvdb": "463422", "tmdb": "290826"}
PLEX_DIG_EPS = [{"grandparentRatingKey": "49854", "parentIndex": 1, "index": n, "title": f"Ep {n}",
                 "originallyAvailableAt": "2026-11-23", "addedAt": 1795618432} for n in range(1, 11)]


class FakeTV:
    def episodes(self, tid):
        return DIG_EPS if tid == 84536 else []

    def lookup(self, imdb, tvdb):
        return {"id": 84536, "status": "Running"} if imdb == "tt36843594" else None


class ShowLinkTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old = (D.DATA_DIR, D.DB_PATH)
        D.DATA_DIR = Path(self.tmp.name)
        D.DB_PATH = D.DATA_DIR / "wanted.db"
        D.init_db(SimpleNamespace(family_mode=False, seed_ignores=[]))
        self.cfg = SimpleNamespace(years=2)
        # Freeze "today" shortly after the fixture episodes aired, so they stay inside the window in later years.
        real_date = R.date

        class FixedDate(real_date):
            @classmethod
            def today(cls):
                return real_date(2026, 12, 1)
        R.date = FixedDate
        self.addCleanup(setattr, R, "date", real_date)

    def tearDown(self):
        D.DATA_DIR, D.DB_PATH = self._old
        self.tmp.cleanup()

    def add_tvmaze_row(self, conn, title, year, tvmaze_id, imdb, track=1):
        cur = conn.execute(
            "INSERT INTO shows (title, year, tvmaze_id, tvmaze_status, imdb_id, in_plex) VALUES (?,?,?,?,?,0)",
            (title, year, tvmaze_id, "Running", imdb))
        conn.execute("INSERT INTO picks (user_id, show_id, track, requested_by) VALUES (?,?,?,?)",
                     (D.household_uid(conn), cur.lastrowid, track, "Me"))
        return cur.lastrowid

    def wanted_for(self, conn, title_like):
        return conn.execute("SELECT COUNT(*) c FROM wanted w JOIN shows s ON s.id=w.show_id WHERE s.title LIKE ?",
                            (title_like,)).fetchone()["c"]

    def test_tracked_before_plex_is_taken_over(self):
        with D.db() as conn:
            dig = self.add_tvmaze_row(conn, "Dig", 2026, 84536, "tt36843594")
            old = self.add_tvmaze_row(conn, "Dig", 2015, 1859, "tt3685510", track=0)   # the 2015 USA series
            by_rk = R.upsert_shows(conn, [PLEX_DIG], PLEX_DIG_EPS)
            R.store_owned(conn, by_rk, PLEX_DIG_EPS)
            self.assertEqual(by_rk["49854"], dig, "Plex should reuse the TVmaze row")
            rows = conn.execute("SELECT id FROM shows WHERE tvmaze_id=84536").fetchall()
            self.assertEqual(len(rows), 1)
            self.assertIsNotNone(conn.execute("SELECT 1 FROM shows WHERE id=?", (old,)).fetchone(),
                                 "Dig (2015) must stay separate")
            self.assertEqual(conn.execute("SELECT track FROM picks WHERE show_id=?", (dig,)).fetchone()["track"], 1)
            R.compute_wanted(conn, self.cfg, FakeTV(), {}, lambda *a, **k: None)
            self.assertEqual(self.wanted_for(conn, "Dig%"), 0)

    def test_existing_duplicate_is_merged(self):
        """The state already in an older database: a Plex row and a separate TVmaze row."""
        with D.db() as conn:
            hid = D.household_uid(conn)
            cur = conn.execute(
                "INSERT INTO shows (title, year, plex_rating_key, in_plex, imdb_id, tvdb_id) VALUES ('Dig (2026)', 2026, '49854', 1, 'tt36843594', '463422')")
            plex_id = cur.lastrowid
            orphan = self.add_tvmaze_row(conn, "Dig", 2026, 84536, "tt36843594")
            conn.execute("INSERT INTO wanted (show_id, season, episode, name, airdate, downloaded) VALUES (?,1,1,'Pilot','2026-11-23',0)", (orphan,))
            by_rk = R.upsert_shows(conn, [PLEX_DIG], PLEX_DIG_EPS)
            R.store_owned(conn, by_rk, PLEX_DIG_EPS)
            self.assertIsNone(conn.execute("SELECT 1 FROM shows WHERE id=?", (orphan,)).fetchone())
            self.assertEqual(conn.execute("SELECT track FROM picks WHERE user_id=? AND show_id=?", (hid, plex_id)).fetchone()["track"], 1)
            R.compute_wanted(conn, self.cfg, FakeTV(), {}, lambda *a, **k: None)
            self.assertEqual(self.wanted_for(conn, "Dig%"), 0)

    def test_same_show_in_two_libraries_counts_both(self):
        with D.db() as conn:
            hid = D.household_uid(conn)
            ids = []
            for rk, lib in (("1", "Murder TV"), ("2", "TV Shows")):
                cur = conn.execute("INSERT INTO shows (title, year, plex_rating_key, in_plex, imdb_id, tvmaze_id, library) VALUES ('Dig (2026)', 2026, ?, 1, 'tt36843594', 84536, ?)", (rk, lib))
                ids.append(cur.lastrowid)
                conn.execute("INSERT INTO picks (user_id, show_id, track) VALUES (?,?,1)", (hid, cur.lastrowid))
            for n in range(1, 11):   # episodes split across the two libraries
                conn.execute("INSERT INTO owned (show_id, season, episode, title, airdate) VALUES (?,1,?,?, '2026-11-23')",
                             (ids[n % 2], n, f"Ep {n}"))
            R.compute_wanted(conn, self.cfg, FakeTV(), {}, lambda *a, **k: None)
            self.assertEqual(self.wanted_for(conn, "Dig%"), 0)

    def test_title_key(self):
        self.assertEqual(showlink.title_key("Dig (2026)"), ("dig", 2026))
        self.assertEqual(showlink.title_key("Dig", 2026), ("dig", 2026))
        self.assertNotEqual(showlink.title_key("Digman!", 2023)[0], "dig")


if __name__ == "__main__":
    unittest.main()
