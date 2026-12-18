import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from wanted import db as D

real_wait = D._wait_for_secret


class SecretKeyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self.patches = [mock.patch.object(D, "DATA_DIR", d), mock.patch.object(D, "SECRET_PATH", d / "secret.key")]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def leftovers(self):
        return sorted(p.name for p in D.DATA_DIR.iterdir() if p.name != "secret.key")

    def test_creates_and_reuses_a_full_key(self):
        k = D.load_secret()
        self.assertEqual(len(k), 32)
        self.assertEqual(D.load_secret(), k)
        self.assertEqual(self.leftovers(), [])
        if os.name != "nt":
            self.assertEqual(D.SECRET_PATH.stat().st_mode & 0o777, 0o600)

    def test_incomplete_key_is_refused(self):
        for bad in (b"", b"short"):
            D.SECRET_PATH.write_bytes(bad)
            with self.assertRaises(D.SecretKeyError):
                D.load_secret()

    def test_no_hard_links_still_creates_one_key(self):
        with mock.patch.object(D.os, "link", side_effect=OSError("not supported")):
            k = D.load_secret()
        self.assertEqual(D.SECRET_PATH.read_bytes(), k)
        self.assertEqual(self.leftovers(), [])

    def test_no_hard_links_never_replaces_a_published_key(self):
        """Without hard links, a second process that loses the race waits for the winner's key."""
        lock = D.SECRET_PATH.with_name("secret.key.lock")
        lock.write_bytes(b"")                       # another process holds the lock
        winner = os.urandom(32)

        def publish():
            time.sleep(0.2)
            D.SECRET_PATH.write_bytes(winner)
            lock.unlink()
        t = threading.Thread(target=publish)
        t.start()
        with mock.patch.object(D.os, "link", side_effect=OSError("not supported")):
            k = D.load_secret()
        t.join()
        self.assertEqual(k, winner)
        self.assertEqual(D.SECRET_PATH.read_bytes(), winner)

    def test_leftover_lock_fails_closed_and_is_never_taken_over(self):
        """Two copies finding the same leftover lock must not both publish a key."""
        lock = D.SECRET_PATH.with_name("secret.key.lock")
        lock.write_bytes(b"")
        old = time.time() - 600
        os.utime(lock, (old, old))
        errors = []

        def start():
            try:
                D.load_secret()
            except D.SecretKeyError as e:
                errors.append(str(e))
        with mock.patch.object(D.os, "link", side_effect=OSError("not supported")), \
                mock.patch.object(D, "_wait_for_secret", side_effect=lambda seconds=10.0: real_wait(0.2)):
            ts = [threading.Thread(target=start) for _ in range(2)]
            for t in ts:
                t.start()
            for t in ts:
                t.join()
        self.assertEqual(len(errors), 2)
        self.assertIn("delete that file", errors[0])
        self.assertTrue(lock.exists())
        self.assertFalse(D.SECRET_PATH.exists())
        self.assertEqual(self.leftovers(), ["secret.key.lock"])

    def test_link_race_returns_the_winners_key(self):
        winner = os.urandom(32)

        def lose(src, dst):
            Path(dst).write_bytes(winner)
            raise FileExistsError(dst)
        with mock.patch.object(D.os, "link", side_effect=lose):
            self.assertEqual(D.load_secret(), winner)
        self.assertEqual(self.leftovers(), [])

    def test_mixed_link_and_no_link_copies_agree_on_one_key(self):
        """Some copies can hard-link and some can't (a flaky share): all must end with one key."""
        real_link = os.link
        calls = []
        guard = threading.Lock()

        def flaky_link(src, dst):
            with guard:
                calls.append(1)
                n = len(calls)
            time.sleep(0.05)
            if n % 2:
                raise OSError("not supported")
            return real_link(src, dst)
        keys, errors = [], []

        def start():
            try:
                keys.append(D.load_secret())
            except Exception as e:  # pragma: no cover - reported below
                errors.append(e)
        with mock.patch.object(D.os, "link", side_effect=flaky_link):
            ts = [threading.Thread(target=start) for _ in range(8)]
            for t in ts:
                t.start()
            for t in ts:
                t.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(keys), 8)
        self.assertEqual(len(set(keys)), 1)
        self.assertEqual(D.SECRET_PATH.read_bytes(), keys[0])
        self.assertEqual(self.leftovers(), [])

    def test_no_link_copy_never_overwrites_a_linking_copy(self):
        """One copy can't hard-link and falls back; another starts right as it publishes.
        Both must end up with the same key."""
        real_link, real_replace = os.link, os.replace
        other = {}
        first = threading.Event()

        def link(src, dst):
            if not first.is_set():                  # the first copy's link fails
                first.set()
                raise OSError("not supported")
            return real_link(src, dst)

        def replace(src, dst):
            def second():
                other["key"] = D.load_secret()
            t = threading.Thread(target=second)
            t.start()
            t.join(0.3)                             # give the second copy its chance to publish first
            other["thread"] = t
            return real_replace(src, dst)
        with mock.patch.object(D.os, "link", side_effect=link), \
                mock.patch.object(D.os, "replace", side_effect=replace):
            mine = D.load_secret()
            other["thread"].join()
        self.assertEqual(other["key"], mine)
        self.assertEqual(D.SECRET_PATH.read_bytes(), mine)

    def test_waiting_gives_up_on_a_damaged_key(self):
        D.SECRET_PATH.write_bytes(b"x")
        with self.assertRaises(D.SecretKeyError):
            D._wait_for_secret(0.2)


if __name__ == "__main__":
    unittest.main()
