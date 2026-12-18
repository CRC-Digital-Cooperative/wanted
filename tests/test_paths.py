"""Where config.ini and data/ go for the Windows app and Docker, and the restart hint."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

PROBE = (
    "import json, plex_wanted; from wanted import paths, db; "
    "a = plex_wanted.parse_args([]); "
    "print(json.dumps({'config': a.config, 'data': str(db.DATA_DIR), 'template': str(db.TEMPLATE), "
    "'runtime': paths.runtime(), 'how': paths.RESTART_HOW}))"
)


def probe(**env):
    e = {k: v for k, v in os.environ.items() if k not in ("WANTED_HOME", "WANTED_DATA_DIR", "WANTED_DOCKER", "INVOCATION_ID")}
    e.update(env)
    out = subprocess.run([sys.executable, "-c", PROBE], cwd=str(ROOT), env=e, capture_output=True, text=True, check=True)
    return json.loads(out.stdout.strip().splitlines()[-1])


class PathsTest(unittest.TestCase):
    def test_source_run_keeps_files_in_app_folder(self):
        r = probe()
        self.assertEqual(Path(r["config"]), ROOT / "config.ini")
        self.assertEqual(Path(r["data"]), ROOT / "data")

    def test_wanted_home_moves_config_and_data(self):
        with tempfile.TemporaryDirectory() as d:
            r = probe(WANTED_HOME=d, WANTED_DOCKER="1")
            home = Path(d).resolve()
            self.assertEqual(Path(r["config"]), home / "config.ini")
            self.assertEqual(Path(r["data"]), home / "data")
            # The page template still comes from the app, not the home folder.
            self.assertEqual(Path(r["template"]), ROOT / "templates" / "index.html")
            self.assertEqual(r["runtime"], "docker")
            self.assertIn("docker restart", r["how"])

    def test_systemd_hint(self):
        # Pretend we're not in a container, so the test also passes when the suite itself runs in Docker.
        code = ("import json; from wanted import paths; paths.in_docker = lambda: False; "
                "print(json.dumps({'runtime': paths.runtime(), 'how': paths.restart_how()}))")
        e = {k: v for k, v in os.environ.items() if k not in ("WANTED_HOME", "WANTED_DATA_DIR", "WANTED_DOCKER")}
        e["INVOCATION_ID"] = "x"
        out = subprocess.run([sys.executable, "-c", code], cwd=str(ROOT), env=e, capture_output=True, text=True, check=True)
        r = json.loads(out.stdout.strip().splitlines()[-1])
        self.assertEqual(r["runtime"], "systemd")
        self.assertIn("systemctl --user restart plex-wanted", r["how"])

    def test_template_uses_placeholder_not_systemctl(self):
        page = (ROOT / "templates" / "index.html").read_text(encoding="utf-8")
        self.assertNotIn("systemctl --user restart plex-wanted", page)
        self.assertIn("__RESTART_HOW__", page)
        self.assertNotIn('"', PROBE_HOW_SAMPLE)


# Hints go inside JS strings in the page, so none may contain a double quote.
PROBE_HOW_SAMPLE = "".join([
    "restart the container (for example: docker restart wanted)",
    "close the Wanted window and open Wanted.exe again",
    "run systemctl --user restart plex-wanted",
    "close the Wanted window and start it again",
    "stop it with Ctrl+C and start it again",
])

if __name__ == "__main__":
    unittest.main()
