"""2026.12.01: stalled days, naming flag data, seasons, stats, request progress,
ratings / Rate these, For You scoring, Discover params, watch history, wanted.local."""
import tempfile
import time
import unittest
import zlib
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import wanted.db as D
from wanted import appicon, auth, family as F, foryou as FY, localname, plex, refresh as R

TODAY = date(2026, 11, 30)


def ep(sn, en, days_ago, name=None):
    d = (TODAY - timedelta(days=days_ago)).isoformat() if days_ago is not None else ""
    return {"season": sn, "number": en, "name": name or f"E{en}", "airdate": d}


def owned(sn, en):
    return {"season": sn, "episode": en, "title": f"E{en}", "airdate": ""}


class SeasonStatsTest(unittest.TestCase):
    def test_complete_partial_airing(self):
        eps = [ep(1, n, 400 - n) for n in range(1, 5)] + [ep(2, n, 100 - n) for n in range(1, 4)] + \
              [ep(3, 1, 3), ep(3, 2, -4)]
        own = [owned(1, n) for n in range(1, 5)] + [owned(2, 1), owned(2, 3), owned(3, 1)]
        rows = {r["season"]: r for r in R.season_stats(eps, {1: 4, 2: 3}, own, lambda s, e: False, TODAY)}
        self.assertTrue(rows[1]["complete"])
        self.assertEqual((rows[2]["owned"], rows[2]["aired"], rows[2]["complete"]), (2, 3, False))
        self.assertFalse(rows[3]["finished"])                      # E02 hasn't aired yet
        self.assertEqual((rows[3]["owned"], rows[3]["aired"]), (1, 1))
        self.assertFalse(R.show_complete(list(rows.values())))
        own.append(owned(2, 2))
        rows = R.season_stats(eps, {1: 4, 2: 3}, own, lambda s, e: False, TODAY)
        self.assertTrue(R.show_complete(rows))                     # S3 still airing but caught up

    def test_ignored_counts_as_handled(self):
        eps = [ep(1, n, 50 - n) for n in range(1, 4)]
        rows = R.season_stats(eps, {1: 3}, [owned(1, 1), owned(1, 2)], lambda s, e: (s, e) == (1, 3), TODAY)
        self.assertTrue(rows[0]["complete"])

    def test_stalled_since(self):
        self.assertEqual(R.stalled_since(0, 100), 100)
        self.assertEqual(R.stalled_since(500, 100), 500)
        self.assertEqual(R.stalled_since(None, None), 0)


class DbCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old = (D.DATA_DIR, D.DB_PATH)
        D.DATA_DIR = Path(self.tmp.name)
        D.DB_PATH = D.DATA_DIR / "wanted.db"
        D.init_db(SimpleNamespace(family_mode=False, seed_ignores=[]))
        with D.db() as conn:
            self.uid = D.household_uid(conn)

    def tearDown(self):
        D.DATA_DIR, D.DB_PATH = self._old
        self.tmp.cleanup()


class StatsAndProgressTest(DbCase):
    def test_stats_and_request_progress(self):
        now = 1_800_000_000
        with D.db() as conn:
            sid = conn.execute("INSERT INTO shows (title, in_plex) VALUES ('Dig', 1)").lastrowid
            rows = [(1, 0, "", 0), (2, 0, "stalled", 0), (3, 0, "downloading", 0), (4, 1, "", now - 3 * 86400),
                    (5, 1, "", now - 600), (6, 0, "", 0)]
            for e, done, qs, comp in rows:
                conn.execute("INSERT INTO wanted (show_id, season, episode, downloaded, qstate, q_completed) VALUES (?,?,?,?,?,?)",
                             (sid, 1, e, done, qs, comp))
            conn.execute("INSERT INTO owned (show_id, season, episode, added_at) VALUES (?, 1, 9, ?)", (sid, now - 3600))
            conn.execute("INSERT INTO owned (show_id, season, episode, added_at) VALUES (?, 1, 8, ?)", (sid, now - 30 * 86400))
            st = R.stats_payload(conn, now=now)
            self.assertEqual((st["missing"], st["stalled"], st["downloading"], st["downloaded"], st["not_in_plex"], st["added_week"]),
                             (2, 1, 1, 2, 1, 1))
            pr = F.request_progress(conn, sid, True)
            self.assertEqual(pr["state"], "stalled")
            self.assertEqual((pr["missing"], pr["downloading"], pr["stalled"], pr["downloaded"]), (2, 1, 1, 2))
            conn.execute("DELETE FROM wanted")
            self.assertEqual(F.request_progress(conn, sid, True)["state"], "in_plex")
            self.assertEqual(F.request_progress(conn, None, False)["state"], "")


class RatingsTest(DbCase):
    def seed(self):
        with D.db() as conn:
            a = conn.execute("INSERT INTO shows (title, year, in_plex, plex_rating_key, last_viewed_at, viewed_leaf_count, leaf_count, tmdb_id)"
                             " VALUES ('Dig', 2026, 1, '10', 2000, 6, 10, '555')").lastrowid
            b = conn.execute("INSERT INTO shows (title, year, in_plex, plex_rating_key, last_viewed_at) VALUES ('Old', 2001, 1, '11', 1000)").lastrowid
            conn.execute("INSERT INTO shows (title, year, in_plex, plex_rating_key) VALUES ('Never', 2020, 1, '12')")
            conn.execute("INSERT INTO movies_owned (rating_key, title, year, tmdb_id, last_viewed_at) VALUES ('20', 'Heat', 1995, 949, 1500)")
            conn.execute("INSERT INTO movies_owned (rating_key, title, year, tmdb_id, last_viewed_at) VALUES ('21', 'NoId', 1990, NULL, 900)")
        return a, b

    def test_rate_list_owner_history(self):
        a, b = self.seed()
        lst = FY.rate_list(self.uid)
        self.assertEqual([i["title"] for i in lst["items"]], ["Dig", "Heat", "Old", "NoId"])
        self.assertEqual(lst["items"][0]["watched_count"], 6)
        self.assertEqual(lst["items"][3]["ref"], "rk:21")
        FY.set_rating(self.uid, "show", a, 5)
        FY.skip_rating(self.uid, "movie", "949")
        self.assertEqual([i["title"] for i in FY.rate_list(self.uid)["items"]], ["Old", "NoId"])
        self.assertEqual(FY.my_ratings(self.uid), {f"show:{a}": 5})
        FY.set_rating(self.uid, "show", a, 0)
        self.assertEqual(FY.my_ratings(self.uid), {})
        with self.assertRaises(ValueError):
            FY.set_rating(self.uid, "show", a, 7)
        with self.assertRaises(ValueError):
            FY.set_rating(self.uid, "movie", "../x", 3)

    def test_rate_list_linked_plex_user(self):
        a, b = self.seed()
        FY.set_watch_link(self.uid, 42)
        with D.db() as conn:
            conn.executemany("INSERT INTO plex_watch (account_id, kind, rating_key, title, viewed_at) VALUES (?,?,?,?,?)",
                             [(42, "show", "11", "Old", 3000), (42, "movie", "20", "Heat", 100), (7, "show", "10", "Dig", 9999)])
        lst = FY.rate_list(self.uid)
        self.assertEqual(lst["source"], "plex_user")
        self.assertEqual([i["title"] for i in lst["items"]], ["Old", "Heat"])
        self.assertNotIn("watched_count", lst["items"][0])   # owner's count, not this person's

    def test_movie_ref_canonical(self):
        self.seed()
        r = FY.set_rating(self.uid, "movie", "rk:20", 4)
        self.assertEqual(r["ref"], "949")
        self.assertEqual(FY.my_ratings(self.uid), {"movie:949": 4})
        self.assertEqual(FY.set_rating(self.uid, "movie", "rk:21", 3)["ref"], "rk:21")

    def test_history_rows_collapse(self):
        rows = plex.history_rows([
            {"type": "episode", "grandparentKey": "/library/metadata/10", "grandparentTitle": "Dig", "viewedAt": 5},
            {"type": "episode", "grandparentRatingKey": "10", "grandparentTitle": "Dig", "viewedAt": 9},
            {"type": "movie", "ratingKey": "20", "title": "Heat", "viewedAt": 7},
            {"type": "track", "ratingKey": "1", "viewedAt": 8},
        ])
        self.assertEqual([(r["kind"], r["rating_key"], r["viewed_at"]) for r in rows], [("show", "10", 9), ("movie", "20", 7)])


def item(i, title=None):
    return {"id": i, "name": title or f"Show {i}", "vote_count": 100}


class ScoreTest(unittest.TestCase):
    names = {1: "Chase", 2: "Rhonda", 3: "Kid"}

    def test_both_liked_reason_and_boost(self):
        seeds = [{"member": 1, "kind": "tv", "tmdb_id": 9, "stars": 5, "title": "Dig"},
                 {"member": 2, "kind": "tv", "tmdb_id": 9, "stars": 4, "title": "Dig"},
                 {"member": 2, "kind": "tv", "tmdb_id": 8, "stars": 5, "title": "Slow Horses"}]
        lists = {("tv", 9): [(item(100), "recommendations"), (item(101), "recommendations")],
                 ("tv", 8): [(item(102), "recommendations")]}
        res = FY.score_candidates([1, 2], seeds, [], lists, set(), 1, self.names)
        self.assertEqual(res[0]["tmdb_id"], 100)
        self.assertEqual(res[0]["reason"], "Because you both liked Dig")
        r102 = next(r for r in res if r["tmdb_id"] == 102)
        self.assertEqual(r102["reason"], "Because Rhonda liked Slow Horses")
        solo = FY.score_candidates([1], seeds, [], lists, set(), 1, self.names)
        self.assertEqual(solo[0]["reason"], "Because you liked Dig")
        self.assertNotIn(102, [r["tmdb_id"] for r in solo])     # Rhonda isn't watching
        three = FY.score_candidates([1, 2, 3], seeds, [], lists, set(), 1, self.names)
        self.assertIn("liked", three[0]["reason"])

    def test_exclude_and_veto(self):
        seeds = [{"member": 1, "kind": "tv", "tmdb_id": 9, "stars": 5, "title": "Dig"}]
        negs = [{"member": 2, "kind": "tv", "tmdb_id": 7, "stars": 1, "title": "Bad Show"}]
        lists = {("tv", 9): [(item(100), "recommendations"), (item(101), "recommendations"), (item(103), "similar")],
                 ("tv", 7): [(item(101), "recommendations")]}
        res = FY.score_candidates([1, 2], seeds, negs, lists, {("tv", 100)}, 1, self.names)
        ids = [r["tmdb_id"] for r in res]
        self.assertNotIn(100, ids)            # excluded (owned / rated / Don't care)
        self.assertNotIn(101, ids)            # vetoed: Rhonda disliked its neighbourhood, only Chase likes it
        self.assertIn(103, ids)
        # Not watching together: Rhonda's dislike doesn't matter
        self.assertIn(101, [r["tmdb_id"] for r in FY.score_candidates([1], seeds, negs, lists, set(), 1, self.names)])

    def test_penalty_when_both_like_but_one_disliked_neighbour(self):
        seeds = [{"member": 1, "kind": "movie", "tmdb_id": 1, "stars": 5, "title": "A"},
                 {"member": 2, "kind": "movie", "tmdb_id": 2, "stars": 5, "title": "B"}]
        negs = [{"member": 2, "kind": "movie", "tmdb_id": 3, "stars": 2, "title": "C"}]
        lists = {("movie", 1): [(item(50), "recommendations"), (item(51), "recommendations")],
                 ("movie", 2): [(item(50), "recommendations"), (item(51), "recommendations")],
                 ("movie", 3): [(item(50), "recommendations")]}
        res = FY.score_candidates([1, 2], seeds, negs, lists, set(), 1, self.names)
        self.assertEqual([r["tmdb_id"] for r in res], [51, 50])     # kept, but ranked lower
        self.assertEqual(res[1]["warned"], [2])


class DiscoverParamsTest(unittest.TestCase):
    def test_params(self):
        p = FY.discover_params({"year_from": "2020", "year_to": "2015", "genre": "35", "rtype": "tv",
                                "sort": "rating", "page": "3"}, "ca", TODAY)
        self.assertEqual(p["primary_release_date.gte"], "2015-01-01")
        self.assertEqual(p["primary_release_date.lte"], "2020-12-31")
        self.assertEqual((p["with_genres"], p["with_release_type"], p["region"]), ("35", "6", "CA"))
        self.assertEqual((p["sort_by"], p["vote_count.gte"], p["page"]), ("vote_average.desc", "200", "3"))
        p = FY.discover_params({"sort": "release", "genre": "x;drop", "rtype": "bogus", "year_from": "1800"}, "US", TODAY)
        self.assertEqual(p["primary_release_date.lte"], TODAY.isoformat())
        self.assertNotIn("with_genres", p)
        self.assertNotIn("with_release_type", p)
        self.assertNotIn("primary_release_date.gte", p)
        self.assertEqual(FY.discover_params({"rtype": "theatrical"})["with_release_type"], "2|3")
        self.assertEqual(FY.discover_params({"min_votes": "50"})["vote_count.gte"], "50")

    def test_owned_match_by_id_or_title(self):
        sets = {"tv_ids": set(), "tv_titles": set(), "mv_ids": {949}, "mv_titles": {"matrix|1999"}}
        self.assertTrue(FY.is_owned(sets, "movie", {"id": 949, "title": "Heat"}))
        self.assertTrue(FY.is_owned(sets, "movie", {"id": 1, "title": "The Matrix", "release_date": "1999-03-31"}))
        self.assertFalse(FY.is_owned(sets, "movie", {"id": 2, "title": "The Matrix", "release_date": "2021-12-22"}))


class LocalNameTest(unittest.TestCase):
    def test_needs_setup_without_avahi_or_zeroconf(self):
        old = (localname._avahi_paths, localname._zeroconf_ok, localname.lan_ip)
        localname._avahi_paths = lambda: None
        localname._zeroconf_ok = lambda: False
        localname.lan_ip = lambda: "192.168.1.50"
        try:
            st = localname.start(8787)
            self.assertTrue(st["needs_setup"])
            self.assertFalse(st["running"])
            cfg = SimpleNamespace(local_name=True, host="0.0.0.0", port=8787, running={"host": "0.0.0.0", "port": 8787})
            full = localname.status(cfg)
            self.assertEqual(full["url"], "http://wanted.local:8787")
            self.assertEqual(full["ip_url"], "http://192.168.1.50:8787")
            self.assertIn("ip_unprivileged_port_start=80", full["commands"]["port80"])
        finally:
            localname._avahi_paths, localname._zeroconf_ok, localname.lan_ip = old
            localname.stop()


class AppBitsTest(unittest.TestCase):
    def test_icon_png(self):
        data = appicon.png(64)
        self.assertTrue(data.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertEqual(int.from_bytes(data[16:20], "big"), 64)

    def test_session_lasts_180_days(self):
        self.assertEqual(auth.SESSION_MAX_AGE, 180 * 86400)
        tok = auth.sign_session(3, b"k" * 32)
        self.assertEqual(auth.read_session(tok, b"k" * 32, now=time.time() + 170 * 86400), 3)


if __name__ == "__main__":
    unittest.main()
