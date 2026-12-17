"""2026.12.01d: no native dialogs (browsers can silently block them), and Ignore all
ignores the whole list in one request."""
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import wanted.db as D
import wanted.refresh as R

PAGE = (Path(__file__).resolve().parent.parent / "templates" / "index.html").read_text(encoding="utf-8")


class NoNativeDialogsTest(unittest.TestCase):
    def test_no_confirm_alert_prompt(self):
        code = "\n".join(l for l in PAGE.splitlines() if not l.strip().startswith("//"))
        for name in ("confirm", "alert", "prompt"):
            hits = re.findall(r"(?<![\w.])(?:window\.)?%s\s*\(" % name, code)
            self.assertEqual(hits, [], f"native {name}() is back")

    def test_modal_pieces_present(self):
        for bit in ('SKIP_PREFIX = "confirmSkip:"', 'key: "ignoreAll"', 'id="btn-reset-prompts"',
                    'aria-modal="true"', 'ev.key === "Escape"', "Don’t ask again", "showCopyBox(text)"):
            self.assertIn(bit, PAGE)


class IgnoreAllTest(unittest.TestCase):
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

    def test_whole_list_in_one_call_and_undo(self):
        cfg = SimpleNamespace(years=5, days=14, tmdb_country="US")
        with D.db() as conn:
            sid = conn.execute("INSERT INTO shows (title, in_plex) VALUES ('Long Show', 1)").lastrowid
            conn.execute("INSERT INTO picks (user_id, show_id, track) VALUES (?, ?, 1)", (D.household_uid(conn), sid))
            eps = [(s, e) for s in range(1, 31) for e in range(1, 51)]          # 1500 episodes
            conn.executemany("INSERT INTO wanted (show_id, season, episode, name, airdate) VALUES (?,?,?,?,?)",
                             [(sid, s, e, "", "2020-01-01") for s, e in eps])
        res = R.add_ignores_batch(cfg, [{"show_id": sid, "season": s, "episode": e} for s, e in eps])
        self.assertTrue(res["ok"])
        self.assertEqual(res["ignored"], 1500)                    # no silent cap at 1000
        with D.db() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) c FROM wanted").fetchone()["c"], 0)
        u = R.undo_ignores_batch(cfg, res["undo"])
        self.assertTrue(u["ok"])
        with D.db() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) c FROM wanted").fetchone()["c"], 1500)

    def test_undo_skips_episodes_now_in_the_library(self):
        cfg = SimpleNamespace(years=5, days=14, tmdb_country="US")
        with D.db() as conn:
            sid = conn.execute("INSERT INTO shows (title, in_plex) VALUES ('Short Show', 1)").lastrowid
            conn.execute("INSERT INTO picks (user_id, show_id, track) VALUES (?, ?, 1)", (D.household_uid(conn), sid))
            conn.executemany("INSERT INTO wanted (show_id, season, episode, name, airdate, q_added) VALUES (?,?,?,?,?,?)",
                             [(sid, 1, 1, "One", "2020-01-01", 111), (sid, 1, 2, "Two", "2020-01-08", 222)])
        res = R.add_ignores_batch(cfg, [{"show_id": sid, "season": 1, "episode": e} for e in (1, 2)])
        with D.db() as conn:   # episode 2 was added to the library meanwhile
            conn.execute("INSERT INTO owned (show_id, season, episode, title, airdate) VALUES (?, 1, 2, 'Two', '2020-01-08')",
                         (sid,))
        u = R.undo_ignores_batch(cfg, res["undo"])
        self.assertEqual(u["restored"], 1)
        with D.db() as conn:
            rows = list(conn.execute("SELECT episode, q_added FROM wanted"))
        self.assertEqual([(r["episode"], r["q_added"]) for r in rows], [(1, 111)])   # download times kept

    def test_undo_with_shared_airdate(self):
        # Two episodes aired the same day; only episode 2 reached the library. Episode 1 must come back.
        cfg = SimpleNamespace(years=5, days=14, tmdb_country="US")
        with D.db() as conn:
            sid = conn.execute("INSERT INTO shows (title, in_plex) VALUES ('Double Bill', 1)").lastrowid
            conn.execute("INSERT INTO picks (user_id, show_id, track) VALUES (?, ?, 1)", (D.household_uid(conn), sid))
            conn.executemany("INSERT INTO wanted (show_id, season, episode, name, airdate) VALUES (?,?,?,?,?)",
                             [(sid, 1, 1, "One", "2020-01-01"), (sid, 1, 2, "Two", "2020-01-01")])
        res = R.add_ignores_batch(cfg, [{"show_id": sid, "season": 1, "episode": e} for e in (1, 2)])
        with D.db() as conn:
            conn.execute("INSERT INTO owned (show_id, season, episode, title, airdate) VALUES (?, 1, 2, 'Two', '2020-01-01')",
                         (sid,))
        u = R.undo_ignores_batch(cfg, res["undo"])
        self.assertEqual(u["restored"], 1)
        with D.db() as conn:
            self.assertEqual([r["episode"] for r in conn.execute("SELECT episode FROM wanted")], [1])


if __name__ == "__main__":
    unittest.main()
