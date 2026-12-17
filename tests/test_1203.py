"""2026.12.03: time-fit picks, planner + calendar, Still watching, bumps, Next up, recap,
My list (manual titles), streaming services mixed with the library, no-media-server mode, support UI."""
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import wanted.db as D
from wanted import config as CF, httputil as H, mediaserver as MS, planner as P, settings as S
from wanted import streaming as ST, watchnext as W, watchprog as WP

ROOT = Path(__file__).resolve().parent.parent
PAGE = (ROOT / "templates" / "index.html").read_text(encoding="utf-8")
TZ = ZoneInfo("America/Chicago")
DAY = 86400


def cfg_from(text: str):
    d = tempfile.mkdtemp()
    p = Path(d) / "config.ini"
    p.write_text(text, encoding="utf-8")
    return CF.Config(p)


def ep(s, e, m=30):
    return {"season": s, "episode": e, "minutes": m, "title": f"Ep {e}", "estimated": False}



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

class FitTest(unittest.TestCase):
    def test_parse_budget(self):
        self.assertEqual(WP.parse_budget("30"), (30, False))
        self.assertEqual(WP.parse_budget("180"), (180, True))
        self.assertEqual(WP.parse_budget(""), (None, False))
        self.assertEqual(WP.parse_budget("bogus"), (None, False))

    def test_movie_fits(self):
        self.assertTrue(WP.movie_fits(95, 120, False))
        self.assertTrue(WP.movie_fits(122, 120, False))        # 3 min slack
        self.assertFalse(WP.movie_fits(130, 120, False))
        self.assertFalse(WP.movie_fits(None, 120, False))      # unknown runtime only with Any / 3 hr+
        self.assertTrue(WP.movie_fits(None, None, False))
        self.assertTrue(WP.movie_fits(200, 180, True))

    def test_fit_episodes(self):
        eps = [ep(1, i, 22) for i in range(1, 11)]
        self.assertEqual(len(WP.fit_episodes(eps, 0, 60)), 2)        # 44 min, a 3rd would be 66
        self.assertEqual(len(WP.fit_episodes(eps, 0, 30)), 1)
        self.assertEqual(WP.fit_episodes(eps, 8, 120), eps[8:])      # only 2 left
        self.assertEqual(WP.fit_episodes(eps, 0, None), [eps[0]])    # Any = just the next one
        self.assertEqual(WP.fit_episodes([ep(1, 1, 50)], 0, 30), [])  # longer than the time never fits
        self.assertEqual(len(WP.fit_episodes(eps, 0, 180, True)), 10)  # 3 hr+ is open-ended (up to 4 h)
        self.assertEqual(WP.range_label(eps[3:6]), "S1E4–E6")
        self.assertEqual(WP.fmt_minutes(66), "1h 6m")

    def test_mood(self):
        self.assertTrue(WP.mood_match("funny", ["Comedy"]))
        self.assertTrue(WP.mood_match("scary", (), [27], "movie"))
        self.assertFalse(WP.mood_match("family", ["Horror"], [27], "movie"))
        self.assertTrue(WP.mood_match("", ["Horror"]))


class ScheduleTest(unittest.TestCase):
    def test_weeknights_window_and_finish(self):
        now = datetime(2026, 11, 30, 21, 0, tzinfo=TZ)        # Monday, after 8 PM: tonight is skipped
        eps = [ep(1, i, 45) for i in range(1, 8)]              # 7 x 45 min, 2 fit in 8-10 PM
        plan = P.schedule_series(eps, P.PRESETS["weeknights"], "20:00", "22:00", now)
        self.assertEqual([len(s["episodes"]) for s in plan], [2, 2, 2, 1])
        self.assertEqual(plan[0]["start"].strftime("%a %H:%M"), "Tue 20:00")
        self.assertEqual(plan[-1]["start"].strftime("%a %b %d"), "Fri Dec 04")
        self.assertEqual(plan[0]["minutes"], 90)
        self.assertTrue(all(s["start"].weekday() < 5 for s in plan))

    def test_weekend_skips_weekdays_and_long_episode(self):
        now = datetime(2026, 11, 30, 9, 0, tzinfo=TZ)
        plan = P.schedule_series([ep(1, 1, 150), ep(1, 2, 30)], [5, 6], "19:00", "21:00", now)
        self.assertEqual(plan[0]["start"].strftime("%a"), "Sat")
        self.assertEqual(len(plan[0]["episodes"]), 1)          # longer than the window: its own session
        self.assertEqual(plan[1]["start"].strftime("%a"), "Sun")

    def test_today_if_not_started_and_bad_input(self):
        now = datetime(2026, 11, 30, 18, 0, tzinfo=TZ)
        plan = P.schedule_series([ep(1, 1)], P.PRESETS["everyday"], "20:00", "22:00", now)
        self.assertEqual(plan[0]["start"].date(), now.date())
        with self.assertRaises(ValueError):
            P.schedule_series([ep(1, 1)], [], "20:00", "22:00", now)
        with self.assertRaises(ValueError):
            P.parse_hm("25:00")
        self.assertEqual(P.describe_rule([0, 1, 2, 3, 4], "20:00", "22:00"), "Weeknights 8 PM–10 PM")

    def test_skips_evenings_already_planned(self):
        now = datetime(2026, 11, 30, 12, 0, tzinfo=TZ)
        busy_start = datetime(2026, 11, 30, 20, 30, tzinfo=TZ).timestamp()
        plan = P.schedule_series([ep(1, 1, 45)], P.PRESETS["everyday"], "20:00", "22:00", now,
                                 busy=[(busy_start, busy_start + 3600)])
        self.assertEqual(plan[0]["start"].strftime("%a"), "Tue")      # tonight already has a plan

    def test_when_label(self):
        now = datetime(2026, 11, 30, 12, 0, tzinfo=TZ).timestamp()
        t = datetime(2026, 11, 30, 20, 0, tzinfo=TZ).timestamp()
        self.assertEqual(P.when_label(int(t), TZ, now), "Tonight 8:00 PM")
        self.assertEqual(P.when_label(int(t + DAY), TZ, now), "Tomorrow 8:00 PM")


class IcsTest(unittest.TestCase):
    def test_ics_format(self):
        start = int(datetime(2026, 12, 1, 20, 0, tzinfo=TZ).timestamp())
        s = {"id": 7, "kind": "show", "title": "Slow Horses; Season 2, part one " + "x" * 60, "detail": "S2E4–E6 · 3 episodes, 2h 6m",
             "user_ids": [1, 2], "start_ts": start, "minutes": 126}
        out = P.ics([s], {1: "Dad", 2: "Kid"}, now=start - DAY)
        self.assertTrue(out.startswith("BEGIN:VCALENDAR\r\nVERSION:2.0\r\n"))
        self.assertTrue(out.endswith("END:VCALENDAR\r\n"))
        self.assertNotRegex(out.replace("\r\n", ""), "\n")            # every line ends in CRLF
        for line in out.split("\r\n"):
            self.assertLessEqual(len(line.encode("utf-8")), 75)
        unfolded = out.replace("\r\n ", "")
        self.assertIn("DTSTART:20261202T020000Z", unfolded)              # 8 PM Chicago = 02:00 UTC next day
        self.assertIn("DTEND:20261202T040600Z", unfolded)
        self.assertIn("UID:wanted-plan-7@wanted.local", unfolded)
        self.assertIn("SUMMARY:Watch: Slow Horses\\; Season 2\\, part one", unfolded)
        self.assertIn("Watching: Dad\\, Kid", unfolded)
        self.assertIn("BEGIN:VALARM", unfolded)
        self.assertIn("TRIGGER:-PT15M", unfolded)


class DbCase(unittest.TestCase):
    def setUp(self):
        self._active = H._ACTIVE_CFG
        H._ACTIVE_CFG = None
        self.tmp = tempfile.TemporaryDirectory()
        self._old = (D.DATA_DIR, D.DB_PATH)
        D.DATA_DIR = Path(self.tmp.name)
        D.DB_PATH = D.DATA_DIR / "wanted.db"
        D.init_db(SimpleNamespace(family_mode=True, seed_ignores=[]))
        self.now = time.time()
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        with D.db() as c:
            c.execute("INSERT INTO users(name, role, plex_account_id, created_at) VALUES ('Dad','admin',1,?)", (stamp,))
            c.execute("INSERT INTO users(name, role, plex_account_id, created_at) VALUES ('Kid','member',555,?)", (stamp,))
            self.dad = c.execute("SELECT id FROM users WHERE name='Dad'").fetchone()[0]
            self.kid = c.execute("SELECT id FROM users WHERE name='Kid'").fetchone()[0]
            for sid, rk, title, genres in ((1, "a1", "Alpha", '["Comedy"]'), (2, "b2", "Bravo", '["Drama"]'), (3, "c3", "Charlie", '["Horror"]')):
                c.execute("INSERT INTO shows (id, plex_rating_key, title, in_plex, genres, runtime) VALUES (?,?,?,1,?,30)", (sid, rk, title, genres))
                for e in range(1, 7):
                    c.execute("INSERT INTO owned (show_id, season, episode, title, duration) VALUES (?,?,?,?,?)", (sid, 1, e, f"E{e}", 22 * 60))

    def tearDown(self):
        D.DATA_DIR, D.DB_PATH = self._old
        H._ACTIVE_CFG = self._active
        self.tmp.cleanup()

    def watch(self, account, rk, eps, at):
        with D.db() as c:
            for e in eps:
                c.execute("INSERT OR REPLACE INTO watch_episodes (account_id, show_rk, season, episode, viewed_at) VALUES (?,?,?,?,?)",
                          (account, rk, 1, e, int(at)))

    def state(self, members):
        with D.db() as c:
            ep_map = WP.show_episodes(c)
            prog = WP.member_progress(c, members, ep_map)
        return ep_map, prog


class UnfinishedTest(DbCase):
    def test_detect_snooze_drop(self):
        self.watch(1, "a1", [1, 2], self.now - 30 * DAY)     # Alpha: stalled a month ago
        self.watch(1, "b2", [1, 2, 3], self.now - 2 * DAY)   # Bravo: recent
        ep_map, prog = self.state([self.dad])
        with D.db() as c:
            out = WP.unfinished(c, [self.dad], 14, self.now, ep_map, prog)
        self.assertEqual([u["title"] for u in out], ["Alpha"])
        self.assertEqual(out[0]["next"], "S1E3")
        self.assertEqual(out[0]["remaining"], 4)
        self.assertEqual(out[0]["remaining_minutes"], 88)
        with D.db() as c:
            self.assertEqual(WP.unfinished(c, [self.dad], 40, self.now, ep_map, prog), [])   # threshold respected
        WP.set_state([self.dad], 1, "snooze", 7)
        with D.db() as c:
            self.assertEqual(WP.unfinished(c, [self.dad], 14, self.now, ep_map, prog), [])
            self.assertTrue(WP.unfinished(c, [self.dad], 14, self.now + 8 * DAY, ep_map, prog))   # back after a week
        WP.set_state([self.dad], 1, "dropped")
        with D.db() as c:
            self.assertNotIn(1, [u["show_id"] for u in WP.unfinished(c, [self.dad], 14, self.now + 30 * DAY, ep_map, prog)])
            self.assertEqual(WP.dropped_shows(c, [self.dad]), {1})
            self.assertEqual(WP.dropped_shows(c, [self.kid]), set())    # per person

    def test_bumps(self):
        self.watch(1, "a1", [1, 2], self.now - 30 * DAY)
        self.watch(1, "b2", [1], self.now - 29 * DAY)                # started right after Alpha stalled
        self.watch(1, "b2", [2, 3, 4, 5, 6], self.now - 20 * DAY)
        self.watch(1, "c3", [1], self.now - 60 * DAY)                # started long before: no bump
        ep_map, prog = self.state([self.dad])
        with D.db() as c:
            n = WP.record_bumps(c, [self.dad], 14, self.now, ep_map, prog)
            WP.record_bumps(c, [self.dad], 14, self.now, ep_map, prog)     # idempotent
            rows = c.execute("SELECT winner_show, loser_show FROM bumps").fetchall()
            stats = WP.bump_stats(c)
            lst = WP.bumped_list(c, [self.dad], {self.dad: "Dad"})
        self.assertGreaterEqual(n, 1)
        self.assertIn((2, 1), [tuple(r) for r in rows])
        self.assertNotIn(3, [r[0] for r in rows])
        self.assertGreater(WP.bump_factor(stats, 2), 1)
        self.assertLess(WP.bump_factor(stats, 1), 1)
        self.assertEqual(lst[0]["winner"], "Bravo")
        self.assertEqual(lst[0]["loser"], "Alpha")

    def test_next_up_group_and_time(self):
        self.watch(1, "a1", [1, 2, 3], self.now - DAY)
        self.watch(555, "a1", [1], self.now - DAY)
        ep_map, prog = self.state([self.dad, self.kid])
        with D.db() as c:
            nu = WP.next_up(c, [self.dad, self.kid], ep_map, prog, 60, False)
            solo = WP.next_up(c, [self.dad], ep_map, WP.member_progress(c, [self.dad], ep_map), 60, False)
        self.assertEqual(nu[0]["range"], "S1E2–E3")          # after the furthest-behind person
        self.assertEqual(nu[0]["count"], 2)
        self.assertEqual(solo[0]["range"], "S1E4–E5")

    def test_recap(self):
        self.watch(1, "a1", [1, 2, 3, 4, 5, 6], self.now - 2 * DAY)
        self.watch(1, "b2", [1], self.now - 10 * DAY)                 # outside the week
        ep_map, prog = self.state([self.dad])
        with D.db() as c:
            r = WP.recap(c, self.dad, ep_map, prog, self.now)
        self.assertEqual(r["episodes"], 6)
        self.assertEqual(r["minutes"], 132)
        self.assertEqual(r["finished"], ["Alpha"])
        self.assertEqual(r["top_genre"], "Comedy")

    def test_planner_storage_and_tokens(self):
        start = int(self.now + DAY)
        sid = P.add_session("movie", "10", "Up", "", [self.dad, self.kid], start, 100, self.dad)
        self.assertEqual([s["id"] for s in P.sessions_for([self.kid])], [sid])
        with self.assertRaises(ValueError):
            P.add_session("movie", "10", "Up", "", [self.dad], start, 2, self.dad)
        with self.assertRaises(PermissionError):
            P.delete_session(sid, 999)
        tok = P.cal_token(self.dad)
        self.assertEqual(P.user_for_token(tok), self.dad)
        self.assertIsNone(P.user_for_token(tok[:-1] + ("A" if tok[-1] != "A" else "B")))
        self.assertIsNone(P.user_for_token("short"))
        new = P.cal_token(self.dad, reset=True)
        self.assertNotEqual(new, tok)
        self.assertIsNone(P.user_for_token(tok))
        P.delete_session(sid, self.kid)
        self.assertEqual(P.sessions_for([self.dad]), [])


class MyListTest(DbCase):
    def add_my_show(self, title="Abbott Elementary", network="ABC"):
        with D.db() as c:
            mid = c.execute("INSERT INTO my_titles (kind, tmdb_id, tvmaze_id, title, genres, runtime, network, added_by, added_at)"
                            " VALUES ('show', 64230, 47480, ?, '[\"Comedy\"]', 22, ?, 1, 0)", (title, network)).lastrowid
            past = int(self.now - 30 * DAY)
            for e in range(1, 6):
                c.execute("INSERT INTO my_episodes (my_id, season, episode, title, airdate, airstamp, minutes) VALUES (?,?,?,?,?,?,?)",
                          (mid, 1, e, f"E{e}", "2020-01-01", past + e, 22))
            c.execute("INSERT INTO my_episodes (my_id, season, episode, title, airdate, airstamp, minutes) VALUES (?,?,?,?,?,?,?)",
                      (mid, 1, 6, "Soon", "2099-01-01", int(self.now + 3600 * 5), 22))
        return mid

    def test_manual_progress_feeds_next_up_and_unfinished(self):
        mid = self.add_my_show()
        ST.mark([self.dad], mid, 1, 2, through=True, now=self.now - DAY)
        ep_map, prog = self.state([self.dad])
        self.assertEqual(len(ep_map[-mid]), 5)                         # unaired episode left out
        self.assertEqual(set(prog[self.dad][-mid]["watched"]), {(1, 1), (1, 2)})
        with D.db() as c:
            nu = WP.next_up(c, [self.dad], ep_map, prog, 60, False)
        mine = [n for n in nu if n["show_id"] == -mid]
        self.assertTrue(mine and mine[0]["mine"])
        self.assertEqual(mine[0]["range"], "S1E3–E4")
        ST.mark([self.dad], mid, 1, 2, through=True, now=self.now - 20 * DAY)   # already marked: unchanged
        with D.db() as c:
            c.execute("UPDATE my_watched SET at = ?", (int(self.now - 20 * DAY),))
        ep_map, prog = self.state([self.dad])
        with D.db() as c:
            un = WP.unfinished(c, [self.dad], 14, self.now, ep_map, prog)
        self.assertEqual([u["show_id"] for u in un], [-mid])
        ST.mark([self.dad], mid, 1, 2, watched=False)
        ep_map, prog = self.state([self.dad])
        self.assertEqual(set(prog[self.dad][-mid]["watched"]), {(1, 1)})
        with self.assertRaises(ValueError):
            ST.mark([self.dad], 9999, 1, 1)

    def test_undo_only_takes_back_new_marks(self):
        mid = self.add_my_show()
        ST.mark([self.dad], mid, 1, 3, now=self.now)                    # Dad saw it already
        added = []
        ST.mark([self.dad, self.kid], mid, 1, 3, now=self.now, added_for=added)
        self.assertEqual(added, [self.kid])                              # only Kid's mark is new
        ST.mark(added, mid, 1, 3, watched=False)                          # what Undo sends
        ep_map, prog = self.state([self.dad, self.kid])
        self.assertIn((1, 3), prog[self.dad][-mid]["watched"])
        self.assertNotIn((1, 3), prog.get(self.kid, {}).get(-mid, {}).get("watched", []))

    def test_my_list_payload_and_airing(self):
        mid = self.add_my_show()
        cfg = SimpleNamespace(timezone="America/Chicago", streaming_services=[], streaming_cable=True)
        items = ST.my_list(cfg, [self.dad])
        it = [i for i in items if i["id"] == mid][0]
        self.assertEqual(it["next"]["label"], "S1E1")
        self.assertEqual(it["aired"], 5)
        self.assertRegex(it["airing"], r"^New episode (tonight|today|tomorrow) at \d")
        self.assertTrue(it["airing"].endswith("on ABC"))
        lbl = ST.airing_label(int(datetime(2026, 12, 1, 20, 0, tzinfo=TZ).timestamp()), "CBS", TZ,
                              datetime(2026, 12, 1, 9, 0, tzinfo=TZ).timestamp())
        self.assertEqual(lbl, "New episode tonight at 8 PM on CBS")

    def test_plan_series_for_my_show(self):
        mid = self.add_my_show()
        with D.db() as c:
            ep_map = WP.show_episodes(c, [-mid])
        self.assertEqual(list(ep_map), [-mid])
        plan = P.schedule_series(ep_map[-mid], [5, 6], "20:00", "21:00", datetime.now(TZ))
        self.assertEqual(sum(len(s["episodes"]) for s in plan), 5)
        res = P.add_series(-mid, "Abbott Elementary", [self.dad], {"days": [5, 6]}, plan, self.dad)
        self.assertEqual(res["sessions"], len(plan))
        self.assertTrue(all(s["ref"] == str(-mid) for s in P.sessions_for([self.dad])))


class FakeAPI:
    """Stands in for TMDB: providers per title, runtimes, discover. No network."""
    def __init__(self, providers, runtimes, discover=()):
        self.providers, self.runtimes, self.disc = providers, runtimes, list(discover)
        self.calls = 0

    def get(self, path, params, cache_name, ttl):
        m = re.match(r"^/(tv|movie)/(\d+)/watch/providers$", path)
        if m:
            names = self.providers.get((m.group(1), int(m.group(2))), [])
            return {"results": {"US": {"flatrate": [{"provider_id": pid, "provider_name": n} for pid, n in names]}}}
        m = re.match(r"^/tv/(\d+)$", path)
        if m:
            return {"episode_run_time": [self.runtimes.get(("tv", int(m.group(1))), 45)]}
        if path.startswith("/discover/"):
            return {"results": self.disc}
        return None

    def peek(self, name, ttl):
        m = re.match(r"^wp-(tv|movie)-(\d+)$", name)
        return self.get(f"/{m.group(1)}/{m.group(2)}/watch/providers", None, name, ttl) if m else None

    def movie(self, tid):
        return {"runtime": self.runtimes.get(("movie", int(tid)))}


class StreamingMixTest(DbCase):
    def setUp(self):
        super().setUp()
        with D.db() as c:
            c.execute("UPDATE shows SET tmdb_id = '100' WHERE id = 1")      # Alpha is in the library as TMDB tv 100
            c.execute("INSERT INTO movies_owned(rating_key, title, year, tmdb_id, view_count, added_at, duration) VALUES ('10','Up',2009,14160,0,5,5760)")
        self.cfg = SimpleNamespace(streaming_services=[8, 15], streaming_cable=False, streaming_region="US", tmdb_country="US",
                                   media_backend="plex", tmdb_read_token="", tmdb_api_key="", timezone="America/Chicago",
                                   unfinished_days=14)

    def recs(self):
        mk = lambda kind, tid, title: {"kind": kind, "tmdb_id": tid, "title": title, "year": 2020, "reason": "Because you liked X",
                                       "genres": ["Comedy"], "warned": [], "poster": "", "overview": "", "vote": 7.5, "cert": ""}
        return [mk("tv", 100, "Alpha"),           # owned in Plex AND on Netflix -> library copy wins
                mk("tv", 200, "Severance"),       # on Apple only -> not on a ticked service
                mk("tv", 300, "Wednesday"),       # on Netflix
                mk("movie", 400, "Long Movie"),   # on Hulu, 150 min
                mk("movie", 500, "Short Movie")]  # on Hulu, 90 min

    def api(self):
        return FakeAPI({("tv", 100): [(8, "Netflix")], ("tv", 200): [(350, "Apple TV+")], ("tv", 300): [(8, "Netflix")],
                        ("movie", 400): [(15, "Hulu")], ("movie", 500): [(15, "Hulu"), (8, "Netflix")]},
                       {("movie", 400): 150, ("movie", 500): 90, ("tv", 300): 50})

    def test_streaming_items_prefer_owned_and_filter_services(self):
        out = W._streaming_items(self.cfg, self.api(), self.recs(), "", None, False, "", set(), [])
        titles = [o["title"] for o in out]
        self.assertNotIn("Alpha", titles)            # the Plex copy wins
        self.assertNotIn("Severance", titles)        # not on a ticked service
        self.assertEqual(titles, ["Wednesday", "Long Movie", "Short Movie"])
        self.assertEqual(out[0]["where"], "On Netflix")
        self.assertEqual(out[2]["where"], "On Hulu +1")        # both ticked services, in TMDB's order
        self.assertTrue(all(o["streaming"] for o in out))

    def test_time_and_snooze_apply_to_streaming(self):
        out = W._streaming_items(self.cfg, self.api(), self.recs(), "", 120, False, "", {("movie", "tmdb:500")}, [])
        titles = [o["title"] for o in out]
        self.assertNotIn("Long Movie", titles)       # 150 min doesn't fit 2 hr
        self.assertNotIn("Short Movie", titles)      # Not tonight
        wed = [o for o in out if o["title"] == "Wednesday"][0]
        self.assertEqual(wed["fit"]["label"], "2 episodes, 1h 40m")

    def test_discover_fallback_when_few_recs(self):
        api = self.api()
        api.disc = [{"id": 300, "name": "Wednesday", "poster_path": "/w.jpg", "genre_ids": [35]}]
        with unittest.mock.patch.object(ST, "discover", lambda cfg, a, k, g=None, pages=1: api.disc if k == "tv" else []):
            out = W._streaming_items(self.cfg, api, [], "", None, False, "", set(), [])
        self.assertEqual([o["title"] for o in out], ["Wednesday"])
        self.assertEqual(out[0]["reason"], "Popular on your services")

    def test_mix_and_labels_in_what_to_watch(self):
        with D.db() as c:
            c.execute("INSERT INTO my_titles (kind, tmdb_id, title, genres, runtime, network, added_by, added_at)"
                      " VALUES ('movie', 777, 'Glass Onion', '[\"Comedy\"]', 139, '', 1, 0)")
        viewer = {"id": self.dad, "name": "Dad", "role": "admin"}
        out = W.what_to_watch(self.cfg, viewer, [self.dad], streaming=True)
        self.assertTrue(out["streaming_on"])
        lib = [i for i in out["items"] if not i.get("streaming")]
        mine = [i for i in out["items"] if i.get("source") == "mine"]
        self.assertTrue(lib and all(i["where"] == "In Plex" for i in lib))
        self.assertEqual([i["title"] for i in mine], ["Glass Onion"])
        self.assertEqual(mine[0]["where"], "On your list")
        off = W.what_to_watch(self.cfg, viewer, [self.dad], streaming=False)
        self.assertFalse(any(i.get("streaming") for i in off["items"]))
        short = W.what_to_watch(self.cfg, viewer, [self.dad], streaming=True, minutes="60")
        self.assertNotIn("Glass Onion", [i["title"] for i in short["items"]])     # 139 min doesn't fit an hour
        self.assertEqual(W._mix([1, 2, 3, 4], ["a", "b"]), [1, 2, "a", 3, 4, "b"])

    def test_show_fit_and_not_tonight_in_library(self):
        self.watch(1, "a1", [1], self.now - DAY)
        viewer = {"id": self.dad, "name": "Dad", "role": "admin"}
        out = W.what_to_watch(self.cfg, viewer, [self.dad], minutes="30")
        self.assertEqual(out["next_up"][0]["title"], "Alpha")
        self.assertEqual(out["next_up"][0]["range"], "S1E2")
        titles = [i["title"] for i in out["items"]]
        self.assertNotIn("Alpha", titles)                   # in Next up, not repeated
        self.assertNotIn("Up", titles)                       # 96 min movie doesn't fit 30 min
        for i in out["items"]:
            if i["kind"] == "show":
                self.assertEqual(i["fit"]["label"], "1 episode, 22m")
        WP.snooze([self.dad], "show", "2")
        out = W.what_to_watch(self.cfg, viewer, [self.dad], minutes="30")
        self.assertNotIn("Bravo", [i["title"] for i in out["items"]])
        out = W.what_to_watch(self.cfg, viewer, [self.dad], minutes="30", mood="scary")
        self.assertEqual([i["title"] for i in out["items"]], ["Charlie"])


class NoServerModeTest(unittest.TestCase):
    def setUp(self):
        self._active = H._ACTIVE_CFG
        H._ACTIVE_CFG = None
        keep_env(self, ("PLEX_TOKEN", "TMDB_TOKEN"))
        for k in ("PLEX_TOKEN", "TMDB_TOKEN"):
            os.environ.pop(k, None)

    def tearDown(self):
        H._ACTIVE_CFG = self._active

    def test_config_and_hosts(self):
        c = cfg_from("[media]\nbackend = none\n[plex]\nurl = http://10.0.0.9:32400\n[downloads]\nclient = none\n"
                     "[streaming]\nservices = 8, 15,337\ncable = true\n")
        self.assertEqual(c.media_backend, "none")
        self.assertTrue(c.media_ready())
        self.assertFalse(S.needs_setup(c))
        self.assertEqual(c.streaming_services, [8, 15, 337])
        self.assertTrue(c.streaming_cable)
        self.assertNotIn("10.0.0.9", H.allowed_hosts(c))     # Plex is never contacted in this mode
        self.assertEqual(MS.dump_libraries(c), ([], [], {}))
        self.assertEqual(MS.read_movies(c), [])
        self.assertEqual(MS.list_accounts(c), [])
        self.assertTrue(ST.enabled(c))

    def test_streaming_hosts_stay_on_allowlist(self):
        c = cfg_from("[media]\nbackend = none\n")
        H.check_url("https://api.themoviedb.org/3/discover/movie?with_watch_providers=8", c)
        H.check_url("https://api.tvmaze.com/schedule?country=US", c)
        for bad in ("https://www.netflix.com/title/1", "https://image.tmdb.org.evil.test/x", "https://fcm.googleapis.com/fcm/send/x",
                    "https://web.push.apple.com/x"):
            with self.assertRaises(H.BlockedHost):
                H.check_url(bad, c)

    def test_settings_save(self):
        c = cfg_from("[plex]\nurl = http://10.0.0.9:32400\n")
        self.assertTrue(S.save_section(c, "streaming", {"services": [8, "15", "x", -3], "cable": True, "region": "us"})["ok"])
        self.assertFalse(S.save_section(c, "streaming", {"services": [], "region": "USA"})["ok"])
        self.assertTrue(S.save_section(c, "unfinished", {"unfinished_days": 1})["ok"])
        self.assertTrue(S.save_section(c, "media_none", {})["ok"])
        f = CF.Config(c.path)
        self.assertEqual((f.streaming_services, f.streaming_cable, f.streaming_region), ([8, 15], True, "US"))
        self.assertEqual(f.unfinished_days, 3)              # clamped
        self.assertEqual(f.media_backend, "none")
        self.assertEqual(f.plex_url, "http://10.0.0.9:32400")  # nothing else touched


class ServerTest(unittest.TestCase):
    """The real app on a temp data dir (single-user): sw.js, calendar feed, planner, My list."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        t = Path(cls.tmp.name)
        (t / "data").mkdir()
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        cls.port = s.getsockname()[1]
        s.close()
        (t / "config.ini").write_text(
            f"[server]\nhost = 127.0.0.1\nport = {cls.port}\n[refresh]\ndaily_refresh = off\n[media]\nbackend = none\n"
            "[downloads]\nclient = none\n[streaming]\nservices = 8\n", encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if k not in ("PLEX_TOKEN", "TMDB_TOKEN")}
        env["WANTED_DATA_DIR"] = str(t / "data")
        cls.log = open(t / "out.log", "w+")
        cls.proc = subprocess.Popen([sys.executable, str(ROOT / "plex_wanted.py"), "--config", str(t / "config.ini")],
                                    cwd=str(ROOT), env=env, stdout=cls.log, stderr=subprocess.STDOUT)
        wait_until_up(cls, "/api/version")

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        try:
            cls.proc.wait(5)
        except Exception:
            cls.proc.kill()
        cls.log.close()
        cls.tmp.cleanup()

    def req(self, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        r = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data,
                                   headers={"Content-Type": "application/json"} if data else {})
        try:
            with urllib.request.urlopen(r, timeout=15) as resp:
                return resp.status, dict(resp.headers), resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read().decode("utf-8", "replace")

    def test_service_worker_and_csp(self):
        code, h, body = self.req("/sw.js")
        self.assertEqual(code, 200)
        self.assertIn("javascript", h["Content-Type"])
        self.assertIn("showNotification" if "showNotification" in body else "notificationclick", body)
        self.assertNotRegex(body, r"https?://")                      # no outside hosts, no push service
        self.assertNotIn("pushManager", body)
        code, h, _ = self.req("/")
        csp = h["Content-Security-Policy"]
        self.assertIn("worker-src 'self'", csp)
        self.assertIn("connect-src 'self'", csp)

    def test_calendar_feed_token(self):
        code, _, _ = self.req("/cal/" + "A" * 32 + ".ics")
        self.assertEqual(code, 404)
        code, _, body = self.req("/api/planner")
        self.assertEqual(code, 200)
        feed = json.loads(body)["feed_path"]
        tok = feed.split("/cal/")[1][:-4]
        start = (datetime.now(TZ) + timedelta(days=1)).strftime("%Y-%m-%dT20:00")
        code, _, body = self.req("/api/plan", {"kind": "movie", "ref": "tmdb:1", "title": "Test Movie", "minutes": 120, "start": start})
        self.assertEqual(code, 200, body)
        code, h, body = self.req(feed)
        self.assertEqual(code, 200)
        self.assertIn("text/calendar", h["Content-Type"])
        self.assertIn("SUMMARY:Watch: Test Movie", body)
        code, _, body = self.req("/api/planner.ics")
        self.assertIn("BEGIN:VEVENT", body)
        code, _, body = self.req("/api/plan", {"kind": "movie", "ref": "x", "title": "Old", "minutes": 60, "start": "2020-01-01T20:00"})
        self.assertEqual(code, 400)
        self.log.flush()
        logtext = Path(self.log.name).read_text()
        self.assertIn("/cal/[hidden]", logtext)
        self.assertNotIn(tok, logtext)                               # the token is never logged
        code, _, body = self.req("/api/cal/reset", {})
        self.assertEqual(self.req(feed)[0], 404)                    # old link stops working

    def test_removed_title_is_a_normal_404(self):
        code, _, body = self.req("/api/mylist/episodes?id=987654")
        self.assertEqual(code, 404)
        self.assertEqual(json.loads(body)["error"], "gone")   # the page reloads its list, no restart banner

    def test_watch_and_mylist_endpoints(self):
        code, _, body = self.req("/api/watch?time=30&mood=funny&streaming=1")
        self.assertEqual(code, 200, body)
        d = json.loads(body)
        self.assertEqual(d["minutes"], "30")
        self.assertIn("next_up", d)
        self.assertIn("still_watching", d)
        code, _, body = self.req("/api/mylist")
        self.assertEqual(code, 200)
        code, _, body = self.req("/api/streaming/providers")
        self.assertEqual(json.loads(body)["ticked"], [8])
        code, _, body = self.req("/api/mylist/add", {"kind": "movie"})
        self.assertEqual(code, 400)
        code, _, body = self.req("/api/bootstrap")
        self.assertEqual(json.loads(body)["media_backend"], "none")


class PageTest(unittest.TestCase):
    def test_support_ui_is_plain_links(self):
        self.assertIn("☕ Support this app", PAGE)
        self.assertIn("Enjoying Wanted?", PAGE)
        self.assertIn("supportCardDone", PAGE)                   # dismissal remembered per device
        self.assertIn("visitN >= 5", PAGE)
        tag = re.search(r'<a[^>]+id="donate-link"[^>]*>', PAGE).group(0)
        self.assertIn('class="support-pill"', tag)
        self.assertIn('rel="noopener noreferrer"', tag)
        self.assertNotRegex(PAGE, r"ko-fi\.com/(widgets|api)|storage\.ko-fi")

    def test_new_views_and_controls(self):
        for s in ('id="view-planner"', 'id="view-mylist"', 'data-wtwtime', "wtwTime", "wtwMood", "wtwStreaming",
                  "Include streaming", "Plan to finish", "Not tonight", "Still watching?", "Next up", "What got bumped",
                  "Subscribe in Calendar", "Turn on reminders", "isSecureContext", "My streaming services", "bigText",
                  "No media server (streaming / cable only)"):
            self.assertIn(s, PAGE)
        self.assertIn('navigator.serviceWorker.register("/sw.js")', PAGE)
        self.assertNotIn("pushManager", PAGE)                   # no Web Push


if __name__ == "__main__":
    unittest.main()
