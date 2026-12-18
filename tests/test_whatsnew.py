"""What's new (2026.12.18): new shows + new seasons from the last 3 months, TV and streaming."""
import json
import tempfile
import time
import unittest
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import wanted.db as D
from wanted import whatsnew as WN

TODAY = date(2026, 12, 18)
NETFLIX = {"name": "Netflix", "country": None}
HULU = {"name": "Hulu", "country": {"code": "US"}}
NBC = {"name": "NBC", "country": {"code": "US"}}
KR = {"name": "Coupang Play", "country": {"code": "KR"}}


def show(sid, name, premiered, web=None, net=None, typ="Scripted"):
    return {"id": sid, "name": name, "premiered": premiered, "type": typ, "webChannel": web, "network": net,
            "genres": ["Drama"], "weight": 50, "image": {"medium": f"https://static.tvmaze.com/{sid}.jpg"},
            "externals": {"imdb": f"tt{sid}"}}


def ep(s, season, number, airdate):
    return {"season": season, "number": number, "airdate": airdate, "show": s}


class FakeTV:
    def __init__(self, broadcast=None, web=None):
        self.broadcast, self.web = broadcast or {}, web or {}
        self.calls = []

    def schedule(self, day, country="US", force=False):
        self.calls.append(("b", day.isoformat()))
        return self.broadcast.get(day.isoformat(), []), None

    def schedule_web(self, day, country="US", force=False):
        self.calls.append(("w", day.isoformat()))
        return self.web.get(day.isoformat(), []), None


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old = (D.DATA_DIR, D.DB_PATH, WN.CACHE)
        D.DATA_DIR = Path(self.tmp.name)
        D.DB_PATH = D.DATA_DIR / "wanted.db"
        WN.CACHE = D.DATA_DIR / "cache" / "whatsnew"
        D.init_db(SimpleNamespace(family_mode=True, seed_ignores=[]))
        self.cfg = SimpleNamespace(schedule_country="US", streaming_services=[], streaming_cable=False,
                                   schedule_images=True, tmdb_enabled=False, tmdb_read_token="", tmdb_api_key="")
        d = lambda n: (TODAY - timedelta(days=n)).isoformat()
        self.d = d
        new_hulu = show(1, "Brand New Hulu Show", d(10), web=HULU)
        s3 = show(2, "Old Netflix Show", "2020-01-01", web=NETFLIX)
        nbc = show(3, "NBC Drama", "2019-09-01", net=NBC)
        rerun = show(4, "Old Rerun", "2010-01-01", net=NBC)
        news = show(5, "Evening News", "2001-01-01", net=NBC, typ="News")
        korea = show(6, "Korean Web Show", d(20), web=KR)
        too_old = show(7, "Premiered Long Ago", d(120), web=NETFLIX)
        self.tv = FakeTV(
            broadcast={d(5): [ep(nbc, 7, 1, d(5)), ep(nbc, 7, 2, d(5)), ep(rerun, 1, 1, d(5)), ep(news, 30, 1, d(5))]},
            web={d(10): [ep(new_hulu, 1, 1, d(10)), ep(new_hulu, 1, 2, d(10))],
                 d(30): [ep(s3, 3, 1, d(30)), ep(s3, 3, 2, d(30))],
                 d(20): [ep(korea, 1, 1, d(20))],
                 d(95): [ep(too_old, 1, 1, d(95))]})

    def tearDown(self):
        D.DATA_DIR, D.DB_PATH, WN.CACHE = self._old
        self.tmp.cleanup()

    def test_finds_new_shows_and_new_seasons(self):
        p = WN.build(self.cfg, self.tv, today=TODAY)
        by = {r["title"]: r for r in p["shows"]}
        self.assertEqual(by["Brand New Hulu Show"]["kind"], "new")
        self.assertTrue(by["Brand New Hulu Show"]["is_streaming"])
        self.assertEqual(by["Brand New Hulu Show"]["network"], "Hulu")
        self.assertEqual(by["Old Netflix Show"]["kind"], "season")
        self.assertEqual(by["Old Netflix Show"]["season"], 3)
        self.assertEqual(by["NBC Drama"]["kind"], "season")
        # newest premiere first
        self.assertEqual(p["shows"][0]["title"], "NBC Drama")

    def test_leaves_out_news_reruns_foreign_and_old(self):
        titles = {r["title"] for r in WN.build(self.cfg, self.tv, today=TODAY)["shows"]}
        self.assertNotIn("Evening News", titles)
        self.assertNotIn("Old Rerun", titles)            # S1E1 of a 2010 show is a re-run listing
        self.assertNotIn("Korean Web Show", titles)      # another country's service
        self.assertNotIn("Premiered Long Ago", titles)   # outside the 3 months

    def test_covers_91_days_and_saves_finished_days(self):
        WN.build(self.cfg, self.tv, today=TODAY)
        self.assertEqual(len(self.tv.calls), 2 * 91)
        self.tv.calls = []
        WN.build(self.cfg, self.tv, today=TODAY)
        # only today and the two days before are asked again
        self.assertEqual(sorted({c[1] for c in self.tv.calls}), [self.d(2), self.d(1), self.d(0)])

    def test_my_services(self):
        self.assertEqual(WN.service_key("Disney Plus"), WN.service_key("Disney+"))
        self.assertEqual(WN.service_key("HBO Max"), WN.service_key("Max"))
        self.assertEqual(WN.service_key("Amazon Prime Video"), WN.service_key("Prime Video"))
        self.assertEqual(WN.service_key("Paramount Plus"), WN.service_key("Paramount+"))
        self.cfg.streaming_services = [15]               # Hulu
        payload = WN.build(self.cfg, self.tv, today=TODAY)
        out = WN._decorate(self.cfg, payload)
        mine = {r["title"] for r in out["shows"] if r["mine"]}
        self.assertEqual(mine, {"Brand New Hulu Show"})
        self.assertTrue(out["services"])
        self.cfg.streaming_cable = True
        mine = {r["title"] for r in WN._decorate(self.cfg, payload)["shows"] if r["mine"]}
        self.assertEqual(mine, {"Brand New Hulu Show", "NBC Drama"})

    def test_library_marks(self):
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        with D.db() as c:
            c.execute("INSERT INTO users(name, role, plex_account_id, created_at) VALUES ('Dad','admin',1,?)", (stamp,))
            c.execute("INSERT INTO shows (id, plex_rating_key, title, in_plex, tvmaze_id) VALUES (9,'k','Old Netflix Show',1,2)")
        out = WN._decorate(self.cfg, WN.build(self.cfg, self.tv, today=TODAY))
        row = next(r for r in out["shows"] if r["tvmaze_id"] == 2)
        self.assertTrue(row["in_plex"])
        self.assertEqual(row["show_id"], 9)
        self.assertNotIn("image_url", row)

    def test_get_builds_in_background(self):
        WN._STATE.update(payload=None, at=0.0, key="", building=False, done=0, total=0, error=None)
        first = WN.get(self.cfg, self.tv)
        self.assertTrue(first["building"])
        for _ in range(200):
            if not WN._STATE["building"]:
                break
            time.sleep(0.02)
        second = WN.get(self.cfg, self.tv)
        self.assertFalse(second["building"])
        self.assertTrue(second["loaded"])
        self.assertIsInstance(second["shows"], list)


class HideAndGlobal(Case):
    def test_hide_networks_genres_languages(self):
        self.assertEqual(WN.hidden(), {"networks": [], "genres": [], "languages": []})
        WN.set_hidden("network", "Hulu", True)
        WN.set_hidden("genre", "Telenovela", True)
        WN.set_hidden("language", "Spanish", True)
        WN.set_hidden("network", "Hulu", False)
        self.assertEqual(WN.hidden(), {"networks": [], "genres": ["Telenovela"], "languages": ["Spanish"]})
        with self.assertRaises(ValueError):
            WN.set_hidden("color", "red", True)
        out = WN._decorate(self.cfg, WN.build(self.cfg, self.tv, today=TODAY))
        self.assertEqual(out["hidden"]["genres"], ["Telenovela"])
        nets = {f["name"]: f["count"] for f in out["facets"]["networks"]}
        self.assertEqual(nets["Hulu"], 1)
        self.assertIn("Drama", {f["name"] for f in out["facets"]["genres"]})

    def test_uses_worldwide_web_schedule_for_netflix(self):
        d = self.d
        netflix_new = show(20, "Netflix Original", d(4), web=NETFLIX)
        peacock_new = show(21, "Peacock Original", d(4), web={"name": "Peacock", "country": {"code": "US"}})
        tv = FakeTV()
        tv.schedule_web_all = lambda day, country="US", force=False: (
            ([ep(netflix_new, 1, 1, d(4)), ep(peacock_new, 1, 1, d(4))] if day.isoformat() == d(4) else []), None)
        titles = {r["title"] for r in WN.build(self.cfg, tv, today=TODAY)["shows"]}
        self.assertEqual(titles, {"Netflix Original", "Peacock Original"})


class Page(unittest.TestCase):
    def test_page_has_whats_new(self):
        page = (Path(__file__).resolve().parent.parent / "templates" / "index.html").read_text(encoding="utf-8")
        self.assertIn('data-filter="whatsnew"', page)
        self.assertIn("/api/whats-new", page)
        self.assertIn('id="wn-mine"', page)
        self.assertIn('id="wn-panel"', page)
        self.assertIn("/api/whats-new/hide", page)

    def test_hide_tracked_button(self):
        page = (Path(__file__).resolve().parent.parent / "templates" / "index.html").read_text(encoding="utf-8")
        self.assertIn('data-exclude="tracked"', page)
        self.assertIn("rows.filter(s => !s.tracked)", page)
        self.assertIn('localStorage.setItem("hideTracked"', page)


if __name__ == "__main__":
    unittest.main()
