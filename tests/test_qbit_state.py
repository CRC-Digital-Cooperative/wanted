"""STALLED / DOWNLOADING flags from qBittorrent torrent state (read-only)."""
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import wanted.db as D
from wanted import qbit, refresh as R

NOW = 1_800_000_000
PACK = "Dig.2026.S01.1080p.10bit.WEBRip.6CH.x265.HEVC-PSA"
SHOWS = [{"id": 1, "title": "Dig (2026)", "year": 2026, "in_plex": 1},
         {"id": 2, "title": "Digman!", "year": 2023, "in_plex": 1}]


def t(name, state, progress, h="a", added=NOW - 86400):
    return {"name": name, "state": state, "progress": progress, "hash": h * 40, "added_on": added}


class KindTest(unittest.TestCase):
    def k(self, state, progress, added=NOW - 86400):
        return qbit.torrent_kind({"state": state, "progress": progress, "added_on": added}, now=NOW)

    def test_stalled(self):
        self.assertEqual(self.k("stalledDL", 0.31), "stalled")
        self.assertEqual(self.k("error", 0.5), "stalled")
        self.assertEqual(self.k("missingFiles", 0.9), "stalled")
        self.assertEqual(self.k("metaDL", 0), "stalled")                       # stuck on metadata for a day
        self.assertEqual(self.k("forcedMetaDL", 0), "stalled")

    def test_metadata_just_added_is_downloading(self):
        self.assertEqual(self.k("metaDL", 0, added=NOW - 60), "downloading")

    def test_finished_is_done_even_if_stalled_up(self):
        for st in ("stalledUP", "uploading", "pausedUP", "stoppedUP", "queuedUP", "forcedUP", "stalledDL", "error"):
            self.assertEqual(self.k(st, 1), "done", st)

    def test_downloading(self):
        for st in ("downloading", "forcedDL", "queuedDL", "checkingDL", "pausedDL", "stoppedDL"):
            self.assertEqual(self.k(st, 0.42), "downloading", st)

    def test_other_states_ignored(self):
        self.assertEqual(self.k("checkingResumeData", 0.3), "")
        self.assertEqual(self.k("moving", 0.3), "")


class HitsTest(unittest.TestCase):
    def test_pack_stalled(self):
        h = qbit.build_hits([t(PACK, "stalledDL", 0.37)], SHOWS, now=NOW)
        self.assertEqual(list(h), [(1, 1, 0)])
        self.assertEqual({k: h[(1, 1, 0)][k] for k in ("kind", "name", "progress", "added_on")},
                         {"kind": "stalled", "name": PACK, "progress": 0.37, "added_on": NOW - 86400})

    def test_finished_beats_stalled_and_downloading(self):
        h = qbit.build_hits([t(PACK, "stalledDL", 0.2, "a"), t("Dig.2026.S01E03.1080p", "stalledUP", 1, "b"),
                             t("Dig.2026.S01E04.1080p", "downloading", 0.42, "c")], SHOWS, now=NOW)
        self.assertEqual(h[(1, 1, 3)]["kind"], "done")
        self.assertEqual(h[(1, 1, 4)]["kind"], "downloading")
        self.assertEqual(h[(1, 1, 0)]["kind"], "stalled")

    def test_digman_stalled_is_not_dig(self):
        h = qbit.build_hits([t("Digman!.S01.1080p.AMZN.WEB-DL.DDP5.1.H.264-NTb", "stalledDL", 0.1)], SHOWS, now=NOW)
        self.assertEqual(list(h), [(2, 1, 0)])


class FakeTV:
    def episodes(self, tid):
        return [{"season": 1, "number": n, "name": f"E{n}", "airdate": (date.today() - timedelta(days=2)).isoformat()}
                for n in range(1, 11)]

    def lookup(self, *a):
        return None


class WantedTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old = (D.DATA_DIR, D.DB_PATH)
        D.DATA_DIR = Path(self.tmp.name)
        D.DB_PATH = D.DATA_DIR / "wanted.db"
        D.init_db(SimpleNamespace(family_mode=False, seed_ignores=[]))

    def tearDown(self):
        D.DATA_DIR, D.DB_PATH = self._old
        self.tmp.cleanup()

    def run_with(self, torrents):
        with D.db() as conn:
            sid = conn.execute("INSERT INTO shows (title, year, plex_rating_key, in_plex, tvmaze_id) VALUES ('Dig (2026)', 2026, '1', 1, 84536)").lastrowid
            conn.execute("INSERT INTO picks (user_id, show_id, track) VALUES (?,?,1)", (D.household_uid(conn), sid))
            hits = qbit.build_hits(torrents, [{"id": sid, "title": "Dig (2026)", "year": 2026, "in_plex": 1}], now=NOW)
            R.compute_wanted(conn, SimpleNamespace(years=2), FakeTV(), hits, lambda *a, **k: None)
            rows = R.wanted_payload(conn)[0]["missing"]
            for n in range(1, 11):
                conn.execute("INSERT INTO upcoming (show_id, season, episode, name, airdate) VALUES (?,1,?,?,?)",
                             (sid, n, f"E{n}", (date.today() - timedelta(days=2)).isoformat()))
            rec = R.recent_payload(conn)
        return rows, rec

    def test_stalled_pack_marks_every_episode(self):
        rows, rec = self.run_with([t(PACK, "stalledDL", 0.37)])
        self.assertEqual(len(rows), 10)
        self.assertTrue(all(e["qstate"] == "stalled" and not e["downloaded"] for e in rows))
        self.assertEqual({r["status"] for r in rec}, {"stalled"})

    def test_downloading_pack_shows_percent(self):
        rows, rec = self.run_with([t(PACK, "downloading", 0.42)])
        self.assertTrue(all(e["qstate"] == "downloading" and e["qprogress"] == 0.42 for e in rows))
        self.assertEqual({(r["status"], r["progress"]) for r in rec}, {("downloading", 0.42)})

    def test_finished_pack_is_plain_downloaded(self):
        rows, rec = self.run_with([t(PACK, "stalledUP", 1)])
        self.assertTrue(all(e["downloaded"] and e["qstate"] == "" for e in rows))
        self.assertEqual({r["status"] for r in rec}, {"downloaded"})


if __name__ == "__main__":
    unittest.main()
