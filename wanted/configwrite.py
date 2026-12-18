"""Edit config.ini in place: keep comments, order, and untouched keys.

Writes are atomic (temp file + rename), keep a config.ini.bak copy of the
previous file, and leave both at mode 600. Values are never logged.
"""
from __future__ import annotations

import configparser
import os
import re
import shutil
import tempfile
import threading
from pathlib import Path

LOCK = threading.Lock()
# Same header rule as ConfigParser: "[name]" at the start, anything after the "]" is ignored.
SECTION_RE = re.compile(r"^\[(.+)\]")
KEY_RE = re.compile(r"^([A-Za-z0-9_.-]+)\s*[=:]")


def clean_value(v) -> str:
    """One line, no control characters (stops anyone injecting extra keys)."""
    s = "" if v is None else str(v)
    if any(ord(c) < 32 or ord(c) == 127 for c in s):
        raise ValueError("That value has a line break or control character in it. Paste it again.")
    if len(s) > 2000:
        raise ValueError("That value is too long.")
    return s.strip()


def _render(key: str, value: str) -> str:
    return f"{key} = {value}" if value != "" else f"{key} ="


def apply_updates(text: str, updates: dict) -> str:
    """updates: {section: {key: value}}. Returns the new file text."""
    lines = text.splitlines()
    pending = {sec.lower(): {k.lower(): (k, clean_value(v)) for k, v in vals.items()} for sec, vals in updates.items()}
    names = {sec.lower(): sec for sec in updates}
    out = []
    cur = None
    skip_cont = False
    skip_indent = 0
    sec_last_idx = {}  # section -> index in out of last non-blank line

    def flush_section(sec):
        """Add keys that were not found to the end of the section."""
        if sec is None or sec not in pending or not pending[sec]:
            return
        idx = sec_last_idx.get(sec, len(out) - 1)
        add = [_render(k, v) for k, v in pending[sec].values()]
        out[idx + 1:idx + 1] = add
        pending[sec] = {}

    key_indent = None  # indent of the last key line in this section (deeper lines continue its value)
    for line in lines:
        indent = len(line) - len(line.lstrip())
        # Like ConfigParser: a header may be indented, unless it's deeper than the key above it
        # (then it's part of that key's value).
        m = SECTION_RE.match(line.strip())
        if m and key_indent is not None and indent > key_indent:
            m = None
        if m:
            key_indent = None
            flush_section(cur)
            cur = m.group(1).strip().lower()
            skip_cont = False
            out.append(line)
            sec_last_idx[cur] = len(out) - 1
            continue
        if skip_cont:
            # continuation lines of a value we replaced: only lines deeper than that key
            # (a sibling key at the same indent is kept)
            if line.strip() and indent > skip_indent:
                continue
            skip_cont = False
        km = KEY_RE.match(line.strip()) if not (key_indent is not None and indent > key_indent) else None
        if km:
            key_indent = indent
        if cur in pending and km and km.group(1).lower() in pending[cur]:
            k, v = pending[cur].pop(km.group(1).lower())
            out.append(line[:indent] + _render(km.group(1), v))   # keep the key's own indent
            skip_cont = True
            skip_indent = indent
            sec_last_idx[cur] = len(out) - 1
            continue
        out.append(line)
        if line.strip() and cur is not None:
            sec_last_idx[cur] = len(out) - 1
    flush_section(cur)
    for sec, vals in pending.items():
        if vals:
            if out and out[-1].strip():
                out.append("")
            out.append(f"[{names[sec]}]")
            out.extend(_render(k, v) for k, v in vals.values())
    return "\n".join(out).rstrip("\n") + "\n"


def _validate(text: str) -> None:
    """Refuse to save text that config.ini's reader couldn't load."""
    try:
        configparser.ConfigParser(interpolation=None).read_string(text)
    except configparser.Error as e:
        where = f" (line {e.lineno})" if getattr(e, "lineno", None) else ""
        raise ValueError("Settings couldn’t be saved because config.ini would no longer load"
                         f"{where}. Nothing was changed.") from None


def _private_copy(src: Path, dst: Path) -> None:
    """Copy src to dst through a private temp file, so the copy is never readable by others."""
    fd, tmp = tempfile.mkstemp(prefix=".config-bak-", suffix=".tmp", dir=str(dst.parent))
    try:
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "wb") as f, open(src, "rb") as r:
            shutil.copyfileobj(r, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, dst)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def write_config(path: Path, updates: dict, template: Path = None) -> None:
    path = Path(path)
    with LOCK:
        if path.exists():
            text = path.read_text(encoding="utf-8")
        elif template and Path(template).exists():
            text = Path(template).read_text(encoding="utf-8")
        else:
            text = "# Wanted settings. Edit in the app under Settings.\n"
        new = apply_updates(text, updates)
        _validate(new)
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            _private_copy(path, path.with_name(path.name + ".bak"))
        fd, tmp = tempfile.mkstemp(prefix=".config-", suffix=".tmp", dir=str(path.parent))
        try:
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                f.write(new)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
