"""2026.12.01b: movie content ratings (G / PG / PG-13 / R / NC-17 / NR)."""
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

import wanted.db as D
from wanted import certs as C, foryou as FY


def rd(country, *pairs):
    return {"iso_3166_1": country, "release_dates": [{"type": t, "certification": c} for t, c in pairs]}


class PickTest(unittest.TestCase):
    def test_us_theatrical_first(self):
        res = [rd("GB", (3, "15")), rd("US", (4, ""), (3, "PG-13"), (6, "TV-14"))]
        self.assertEqual(C.from_release_dates(res, "US"), "PG-13")

    def test_country_then_us_then_nr(self):
        res = [rd("CA", (3, "14A")), rd("US", (3, "R"))]
        self.assertEqual(C.from_release_dates(res, "CA"), "14A")
        self.assertEqual(C.from_release_dates(res, "DE"), "R")          # no DE rating -> US
        self.assertEqual(C.from_release_dates([rd("US", (3, ""))], "US"), "NR")
        self.assertEqual(C.from_release_dates([], "US"), "NR")
        # an explicit "NR"/"Unrated" doesn't beat a real rating on another release
        self.assertEqual(C.from_release_dates([rd("US", (3, "NR"), (4, "PG"))], "US"), "PG")

    def test_normalize(self):
        self.assertEqual(C.normalize("pg-13"), "PG-13")
        self.assertEqual(C.normalize("Unrated"), "NR")
        self.assertEqual(C.normalize("TV-MA"), "")            # not a US movie rating
        self.assertEqual(C.plex_label("gb/15"), "15")
        self.assertEqual(C.plex_label("PG-13"), "PG-13")
        self.assertEqual(C.plex_label("Not Rated"), "NR")
        self.assertEqual(C.plex_label(""), "")

    def test_from_detail(self):
        self.assertEqual(C.from_detail({"release_dates": {"results": [1]}}), [1])
        self.assertEqual(C.from_detail({"id": 5, "results": [2]}), [2])
        self.assertIsNone(C.from_detail({"title": "x"}))
        self.assertIsNone(C.from_detail(None))


class FilterParamsTest(unittest.TestCase):
    def test_discover_cert_params(self):
        p = FY.discover_params({"cert": "PG-13"}, "CA")
        self.assertEqual((p["certification_country"], p["certification"]), ("US", "PG-13"))
        p = FY.discover_params({"cert": "upto_pg"})
        self.assertEqual((p["certification.gte"], p["certification.lte"]), ("G", "PG"))   # NR left out
        self.assertNotIn("certification", p)
        p = FY.discover_params({"cert": "upto_pg13"})
        self.assertEqual(p["certification.lte"], "PG-13")
        for bad in ("", "X", "PG-13;drop"):
            p = FY.discover_params({"cert": bad})
            self.assertFalse(any(k.startswith("certification") for k in p))


class AllowedTest(unittest.TestCase):
    def test_allowed(self):
        self.assertTrue(C.allowed("upto_pg", "G"))
        self.assertFalse(C.allowed("upto_pg", "PG-13"))      # TMDB matched a PG re-release; we show PG-13
        self.assertFalse(C.allowed("upto_pg13", "NR"))
        self.assertTrue(C.allowed("R", ""))                  # unknown is kept
        self.assertTrue(C.allowed("", "R"))


class FakeApi:
    def __init__(self, cached=None, answers=None):
        self.cached, self.answers, self.fetched = cached or {}, answers or {}, []

    def peek(self, name, ttl):
        return self.cached.get(name)

    def get(self, path, params, name, ttl):
        self.fetched.append(path)
        return self.answers.get(path)


class LookupTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old = (D.DATA_DIR, D.DB_PATH)
        D.DATA_DIR = Path(self.tmp.name)
        D.DB_PATH = D.DATA_DIR / "wanted.db"
        D.init_db(SimpleNamespace(family_mode=False, seed_ignores=[]))

    def tearDown(self):
        D.DATA_DIR, D.DB_PATH = self._old
        self.tmp.cleanup()

    def test_lookup_caches_and_reuses(self):
        api = FakeApi(
            cached={"moviefull-1": {"release_dates": {"results": [rd("US", (3, "G"))]}}},
            answers={"/movie/2/release_dates": {"id": 2, "results": [rd("US", (3, "R"))]},
                     "/movie/3/release_dates": {"id": 3, "results": []}})
        got = C.lookup(api, [1, 2, 3, 2])
        self.assertEqual(got, {1: "G", 2: "R", 3: "NR"})
        self.assertEqual(sorted(api.fetched), ["/movie/2/release_dates", "/movie/3/release_dates"])   # 1 came from cache (threads: any order)
        api.fetched.clear()
        self.assertEqual(C.lookup(api, [1, 2, 3]), {1: "G", 2: "R", 3: "NR"})
        self.assertEqual(api.fetched, [])                    # stored in movie_cert, no new calls

    def test_max_new_and_stale_nr(self):
        api = FakeApi(answers={f"/movie/{i}/release_dates": {"results": [rd("US", (3, "PG"))]} for i in range(10, 20)})
        got = C.lookup(api, list(range(10, 20)), max_new=4)
        self.assertEqual(len(got), 4)
        with D.db() as conn:
            C.store(conn, 50, "NR", "US")
            conn.execute("UPDATE movie_cert SET checked_at = ? WHERE tmdb_id = 50", (time.time() - 8 * 86400,))
            self.assertNotIn(50, C.known(conn, [50]))             # unrated re-checked after a week
            self.assertEqual(C.known(conn, [50], any_age=True), {50: "NR"})
            self.assertEqual(C.known(conn, [50], "CA"), {})       # stored for another country


    def test_labels_plex_first_then_stored(self):
        with D.db() as conn:
            conn.execute("INSERT INTO movies_owned (rating_key, title, year, tmdb_id, content_rating) VALUES ('1','A',2000,100,'gb/15')")
            conn.execute("INSERT INTO movies_owned (rating_key, title, year, tmdb_id, content_rating) VALUES ('2','B',2000,101,'')")
            C.store(conn, 100, "R", "US")
            C.store(conn, 101, "PG", "US")
            self.assertEqual(C.labels(conn, [100, 101, 102]), {100: "15", 101: "PG"})

    def test_fill_and_filter(self):
        with D.db() as conn:
            C.store(conn, 7, "G", "US")
        api = FakeApi(answers={"/movie/8/release_dates": {"results": [rd("US", (3, "NC-17"))]}})
        cfg = SimpleNamespace(tmdb_country="US", tmdb_read_token="x", tmdb_api_key="")
        import wanted.tmdb as T
        old = T.configured
        T.configured = lambda c: True
        try:
            items = C.fill(cfg, [{"tmdb_id": 7}, {"kind": "movie", "tmdb_id": 8}, {"kind": "show", "tmdb_id": 9}], api=api)
        finally:
            T.configured = old
        self.assertEqual([i.get("cert") for i in items], ["G", "NC-17", None])
        self.assertTrue(C.matches_filter("", ""))
        self.assertTrue(C.matches_filter("upto_pg13", "PG"))
        self.assertFalse(C.matches_filter("upto_pg13", ""))      # unknown doesn't pass a filter

    def test_everywhere_views(self):
        from wanted import movies as M
        from wanted import refresh as R
        import wanted.refresh as RR
        with D.db() as conn:
            conn.execute("INSERT INTO movies_owned (rating_key, title, year, tmdb_id, content_rating, last_viewed_at)"
                         " VALUES ('5','Heat',1995,949,'R',100)")
            conn.execute("INSERT INTO movie_collections (id, name) VALUES (1, 'C')")
            conn.execute("INSERT INTO movie_parts (collection_id, tmdb_id, title, year, release_date, status, release_type, released, owned)"
                         " VALUES (1, 77, 'Missing One', 2001, '2001-01-01', 'Released', 'theatrical', 1, 0)")
            conn.execute("INSERT INTO movie_picks (tmdb_id, state) VALUES (77, 'track')")
            C.store(conn, 77, "PG-13", "US")
            uid = D.household_uid(conn)
            rid = conn.execute("INSERT INTO movie_requests (tmdb_id, title, year, collection, requested_by, note, status, auto, seen,"
                               " prev_state, created_at) VALUES (77,'Missing One',2001,'C',?, '', 'added', 1, 0, '', '')", (uid,)).lastrowid
            req = M.request_public(conn, conn.execute("SELECT * FROM movie_requests WHERE id=?", (rid,)).fetchone())
        self.assertEqual(req["cert"], "PG-13")                          # Requests / My shows
        items = FY.rate_list(uid)["items"]
        self.assertEqual([(i["title"], i.get("cert")) for i in items], [("Heat", "R")])   # Rate these (Plex rating)
        old = RR.DATA_DIR
        RR.DATA_DIR = D.DATA_DIR
        try:
            with D.db() as conn:
                R.write_exports(conn, SimpleNamespace(years=5, days=14, tmdb_country="US"))
            txt = (D.DATA_DIR / "wanted.txt").read_text()
        finally:
            RR.DATA_DIR = old
        self.assertIn("Missing One 2001 [PG-13]", txt)                 # wanted.txt movies


if __name__ == "__main__":
    unittest.main()
