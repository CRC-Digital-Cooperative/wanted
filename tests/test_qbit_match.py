import unittest

from wanted import qbit

SHOWS = [
    {"id": 1, "title": "Dig (2026)", "year": 2026, "in_plex": 1},
    {"id": 2, "title": "Digman!", "year": 2023, "in_plex": 1},
    {"id": 3, "title": "Law & Order: Special Victims Unit", "year": 1999, "in_plex": 1},
    {"id": 4, "title": "Grey's Anatomy", "year": 2005, "in_plex": 1},
    {"id": 5, "title": "The Office (US)", "year": 2005, "in_plex": 1},
    {"id": 6, "title": "9-1-1", "year": 2018, "in_plex": 1},
    {"id": 7, "title": "NCIS: Origins", "year": 2024, "in_plex": 1},
]


def hits(name, files=None, h="a" * 40):
    return qbit.match_to_shows([{"name": name, "hash": h}], SHOWS, {h: files} if files else None)


class SeasonPackTest(unittest.TestCase):
    def test_dig_season_pack(self):
        r = hits("Dig.2026.S01.1080p.10bit.WEBRip.6CH.x265.HEVC-PSA")
        self.assertEqual(set(r), {(1, 1, 0)})          # every S01 episode (E01-E10) counts as downloaded
        p = qbit.parse_release_name("Dig.2026.S01.1080p.10bit.WEBRip.6CH.x265.HEVC-PSA")
        self.assertEqual((p["title"], p["year"], p["seasons"]), (["dig"], 2026, {1}))

    def test_dig_pack_marks_all_ten_episodes_in_wanted(self):
        r = hits("Dig.2026.S01.1080p.10bit.WEBRip.6CH.x265.HEVC-PSA")
        for e in range(1, 11):
            self.assertTrue((1, 1, e) in r or (1, 1, 0) in r)

    def test_digman_matches_digman_not_dig(self):
        r = hits("Digman!.S01.1080p.AMZN.WEB-DL.DDP5.1.H.264-NTb")
        self.assertEqual(set(r), {(2, 1, 0)})
        self.assertFalse(any(k[0] == 1 for k in r))

    def test_season_words_ranges_complete(self):
        self.assertEqual(set(hits("Digman! Season 1 1080p")), {(2, 1, 0)})
        self.assertEqual(set(hits("Digman.S01-S03.1080p.WEB")), {(2, 1, 0), (2, 2, 0), (2, 3, 0)})
        self.assertEqual(set(hits("Digman.S01-03.720p")), {(2, 1, 0), (2, 2, 0), (2, 3, 0)})
        self.assertEqual(set(hits("Digman.Seasons.1.to.2.1080p")), {(2, 1, 0), (2, 2, 0)})
        self.assertEqual(set(hits("Digman.COMPLETE.1080p.WEB-DL")), {(2, -1, 0)})

    def test_file_list_preferred(self):
        files = ["Dig.2026.S01.1080p/Dig.2026.S01E01.1080p.mkv", "Dig.2026.S01.1080p/Dig.2026.S01E02.1080p.mkv",
                 "Dig.2026.S01.1080p/Sample/dig.sample.S01E03.mkv", "Dig.2026.S01.1080p/info.nfo"]
        r = hits("Dig.2026.S01.1080p.10bit.WEBRip.6CH.x265.HEVC-PSA", files)
        self.assertEqual(set(r), {(1, 1, 1), (1, 1, 2)})

    def test_folder_per_season_files(self):
        r = hits("Digman Complete Series", ["Digman/Season 2/03 - Arky.mkv"])
        self.assertEqual(set(r), {(2, 2, 3)})


class EpisodeTokenTest(unittest.TestCase):
    def test_multi_episode(self):
        self.assertEqual(set(hits("Digman!.S01E01E02.1080p")), {(2, 1, 1), (2, 1, 2)})
        self.assertEqual(set(hits("Digman.S01E01-E03.720p")), {(2, 1, 1), (2, 1, 2), (2, 1, 3)})
        self.assertEqual(set(hits("Digman.S01E01-03.720p")), {(2, 1, 1), (2, 1, 2), (2, 1, 3)})
        self.assertEqual(set(hits("Digman 1x04 HDTV")), {(2, 1, 4)})

    def test_single_episode_with_year(self):
        self.assertEqual(set(hits("Dig.2026.S01E05.1080p.WEB.h264-ETHEL")), {(1, 1, 5)})
        self.assertEqual(set(hits("Dig S01E05 1080p")), {(1, 1, 5)})


class TitleTest(unittest.TestCase):
    def test_punctuation_and_ampersand(self):
        self.assertEqual(set(hits("Law.and.Order.Special.Victims.Unit.S27E05.720p")), {(3, 27, 5)})
        self.assertEqual(set(hits("Law & Order Special Victims Unit S27E05")), {(3, 27, 5)})
        self.assertEqual(set(hits("Greys.Anatomy.S22E04.1080p")), {(4, 22, 4)})
        self.assertEqual(set(hits("The.Office.US.S09E01.720p")), {(5, 9, 1)})
        self.assertEqual(set(hits("9-1-1.S09E05.1080p")), {(6, 9, 5)})
        self.assertEqual(set(hits("NCIS.Origins.S02E08.1080p")), {(7, 2, 8)})
        self.assertEqual(set(hits("[TGx] NCIS_Origins_S02E08_720p.mkv")), {(7, 2, 8)})

    def test_no_partial_title(self):
        self.assertEqual(hits("Digging.For.Gold.S01E01"), {})
        self.assertEqual(hits("NCIS.S23E01.1080p"), {})


if __name__ == "__main__":
    unittest.main()


class FileListFetchTest(unittest.TestCase):
    def test_fetch_once_per_hash_and_read_only_get(self):
        import io, json, tempfile, os
        from types import SimpleNamespace
        calls = []

        class Op:
            def open(self, req, timeout=0):
                calls.append((req.get_method(), req.full_url))
                return io.BytesIO(json.dumps([{"name": "Dig/Dig.S01E01.mkv"}]).encode())

        items = [{"name": "Dig.2026.S01.1080p", "hash": "b" * 40}, {"name": "Dig.2026.S01E02.1080p", "hash": "c" * 40}]
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "qbit_files.json")
            cfg = SimpleNamespace(qbit_url="http://127.0.0.1:8080")
            r1 = qbit.fetch_file_lists(cfg, items, Op(), cache_path=path)
            r2 = qbit.fetch_file_lists(cfg, items, Op(), cache_path=path)
        self.assertEqual(r1, r2)
        self.assertEqual(len(calls), 1)                       # pack only, once
        self.assertEqual(calls[0][0], "GET")
        self.assertIn("/api/v2/torrents/files?hash=" + "b" * 40, calls[0][1])
