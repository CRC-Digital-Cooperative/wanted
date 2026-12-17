"""2026.12.17: show search finds streaming-only shows and copes with a wrong word.

"Always Murder in the building" (one wrong word) has to find "Only Murders in the Building"
(a Hulu show) in both searches: My list (TMDB + TVmaze) and the Wanted tab (TVmaze).
No network: TMDB and TVmaze are fakes that behave like the real ones closely enough.
"""
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import wanted.db as D
from wanted import streaming as ST
from wanted import tvmaze as TVM
from wanted.util import relaxed_queries, title_score

OMITB = {"id": 107113, "name": "Only Murders in the Building", "first_air_date": "2021-08-31",
         "media_type": "tv", "poster_path": "/omitb.jpg", "overview": "Three strangers..."}
OTHER = [
    {"id": 1, "name": "Murder in the First", "first_air_date": "2014-06-09", "media_type": "tv"},
    {"id": 2, "title": "Murder on the Orient Express", "release_date": "2017-11-03", "media_type": "movie"},
    {"id": 3, "name": "Always Sunny", "first_air_date": "2005-08-04", "media_type": "tv"},
]
MAZE = {"id": 53357, "name": "Only Murders in the Building", "premiered": "2021-08-31", "status": "Running",
        "network": None, "webChannel": {"name": "Hulu"}, "externals": {"thetvdb": 383275, "imdb": "tt11691774"}}
MAZE_ONLY = {"id": 99999, "name": "Only Murders Podcast Show", "premiered": "2024-01-01", "status": "Running",
             "network": None, "webChannel": {"name": "Some Stream"}, "externals": {}}


def _words(s):
    return re.findall(r"[a-z0-9]+", s.lower())


class FakeTMDB:
    """Like TMDB's search: every query word has to start a word of the title."""

    def __init__(self, catalog):
        self.catalog = catalog
        self.calls = []

    def get(self, path, params, key, ttl):
        self.calls.append((path, dict(params or {})))
        if path == "/search/multi":
            qw = _words(params["query"])
            res = [r for r in self.catalog
                   if all(any(t.startswith(w) for t in _words(r.get("name") or r.get("title") or "")) for w in qw)]
            return {"results": res}
        if path.startswith("/find/"):
            val = path.split("/")[-1]
            if (params["external_source"], val) in (("tvdb_id", "383275"), ("imdb_id", "tt11691774")):
                return {"tv_results": [dict(OMITB)]}
            return {"tv_results": []}
        return {}


class FakeTV(TVM.TVmaze):
    """Like TVmaze's fuzzy search: any shared real word is a hit."""

    def __init__(self, shows):
        self.shows = shows
        self.queries = []

    def _read_cache(self, name, ttl_hours=None):     # no disk cache in tests
        return None, False

    def _write_cache(self, name, data):
        pass

    def get(self, url, timeout=40, retries=6):
        self.timeouts = (timeout, retries)
        from urllib.parse import unquote
        q = unquote(url.split("q=", 1)[1])
        self.queries.append(q)
        qw = {w for w in _words(q) if w not in ("the", "in", "a")}
        hits = [{"score": 1, "show": s} for s in self.shows
                if qw & (set(_words(s["name"])) | {w.rstrip("s") for w in _words(s["name"])})]
        return 200, hits


def tv_client(shows):
    return FakeTV(shows)


class SlowTVmaze(unittest.TestCase):
    def test_search_gives_up_fast(self):
        tv = FakeTV([dict(MAZE)])
        tv.search("Only Murders")
        self.assertLessEqual(tv.timeouts[0] * tv.timeouts[1], 20)

    def test_search_is_cached_a_day(self):
        tv = FakeTV([dict(MAZE)])
        store = {}
        tv._read_cache = lambda name, ttl=None: (store.get(name), name in store)
        tv._write_cache = lambda name, data: store.__setitem__(name, data)
        tv.search("Only Murders")
        tv.search("Only Murders")
        self.assertEqual(tv.queries, ["Only Murders"])


class Helpers(unittest.TestCase):
    def test_score_prefers_the_right_show(self):
        q = "Always Murder in the building"
        self.assertGreater(title_score(q, "Only Murders in the Building"), title_score(q, "Murder in the First"))
        self.assertGreater(title_score(q, "Only Murders in the Building"), title_score(q, "Always Sunny"))
        self.assertEqual(title_score("the office", "The Office"), 1.0)

    def test_relaxed_queries_leave_one_word_out(self):
        out = relaxed_queries("Always Murder in the building")
        self.assertIn("Murder in the building", out)
        self.assertTrue(all(len(x.split()) == 4 for x in out))
        self.assertEqual(relaxed_queries("Severance"), [])


class Searches(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old = (D.DATA_DIR, D.DB_PATH)
        D.DATA_DIR = Path(self.tmp.name)
        D.DB_PATH = D.DATA_DIR / "wanted.db"
        D.init_db(SimpleNamespace(family_mode=True, seed_ignores=[]))

    def tearDown(self):
        D.DATA_DIR, D.DB_PATH = self._old
        self.tmp.cleanup()

    def cfg(self, key=True):
        return SimpleNamespace(tmdb_enabled=True, tmdb_read_token="x" if key else "", tmdb_api_key="")

    def test_wanted_tab_search_forgives_a_wrong_word(self):
        tv = tv_client([dict(MAZE)])
        rows = tv.search_loose("Always Murder in the building")
        self.assertEqual(rows[0]["name"], "Only Murders in the Building")
        self.assertTrue(rows[0]["is_streaming"])
        self.assertEqual(rows[0]["network"], "Hulu")

    def test_my_list_finds_streaming_show_with_typo_tmdb_key(self):
        api = FakeTMDB([dict(OMITB)] + [dict(o) for o in OTHER])
        tv = tv_client([dict(MAZE)])
        res = ST.search(self.cfg(), tv, api, "Always Murder in the building")
        self.assertTrue(res)
        self.assertEqual(res[0]["title"], "Only Murders in the Building")
        self.assertEqual(res[0]["tmdb_id"], 107113)
        self.assertEqual(sum(1 for r in res if r["title"] == "Only Murders in the Building"), 1)

    def test_my_list_uses_tvmaze_when_tmdb_misses_it(self):
        api = FakeTMDB([dict(o) for o in OTHER])          # TMDB knows other "murder" titles only
        tv = tv_client([dict(MAZE), dict(MAZE_ONLY)])
        res = ST.search(self.cfg(), tv, api, "Only Murders in the Building")
        titles = [r["title"] for r in res]
        self.assertEqual(titles[0], "Only Murders in the Building")
        self.assertEqual(res[0]["tmdb_id"], 107113)      # resolved through TheTVDB id
        only = [r for r in res if r["title"] == "Only Murders Podcast Show"]
        self.assertEqual(len(only), 1)
        self.assertEqual(only[0]["tvmaze_id"], 99999)     # TMDB doesn't know it: kept as a TVmaze show

    def test_my_list_without_tmdb_key(self):
        tv = tv_client([dict(MAZE)])
        res = ST.search(self.cfg(key=False), tv, None, "Always Murder in the building")
        self.assertEqual(res[0]["title"], "Only Murders in the Building")
        self.assertEqual(res[0]["tvmaze_id"], 53357)

    def test_exact_match_makes_no_extra_tmdb_searches(self):
        api = FakeTMDB([dict(OMITB)])
        tv = tv_client([dict(MAZE)])
        ST.search(self.cfg(), tv, api, "Only Murders in the Building")
        self.assertEqual(sum(1 for p, _ in api.calls if p == "/search/multi"), 1)
        self.assertEqual(tv.queries, ["Only Murders in the Building"])


if __name__ == "__main__":
    unittest.main()
