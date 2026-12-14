"""Set the app version shown in Wanted (footer, Settings > About) from a release tag.

Usage: python packaging/stamp_version.py V2026.12.14

Rewrites APP_VERSION in wanted/util.py and PAGE_VERSION in templates/index.html
(they must match, or the page asks for a restart). The release workflow runs
this before building, so every download says the version of its release.
"""
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def version_from_tag(tag: str) -> str:
    v = tag.strip()
    if v[:1] in ("v", "V"):
        v = v[1:]
    if not re.fullmatch(r"[0-9A-Za-z][0-9A-Za-z.\-]{0,40}", v):
        raise SystemExit(f"Not a usable version tag: {tag!r}")
    return v


def stamp(version: str, root: Path = ROOT) -> None:
    for rel, pattern, repl in (
        ("wanted/util.py", r'^APP_VERSION = "[^"]*"(?=\r?$)', f'APP_VERSION = "{version}"'),
        ("templates/index.html", r'^([ \t]*)const PAGE_VERSION = "[^"]*";(?=\r?$)', rf'\g<1>const PAGE_VERSION = "{version}";'),
    ):
        path = root / rel
        with open(path, encoding="utf-8", newline="") as f:  # keep CRLF on Windows checkouts
            text = f.read()
        new, n = re.subn(pattern, repl, text, count=1, flags=re.M)
        if n != 1:
            raise SystemExit(f"Could not find the version line in {rel}")
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write(new)


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    v = version_from_tag(sys.argv[1])
    stamp(v)
    print("Version set to", v)
