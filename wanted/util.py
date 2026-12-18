"""Shared helpers. Matching rules follow /workspace/plex-scan/recent_missing.py."""
from __future__ import annotations

import re
import unicodedata
from collections import Counter
from datetime import date, datetime, timezone
from typing import Any, Optional

IGNORE_RE = re.compile(r"^(?P<title>.+?)\s+S(?P<season>\d+)E(?P<episode>\d+)\s*$", re.I)
EP_CODE_RE = re.compile(r"S(\d+)E(\d+)", re.I)
EP_ALT_RE = re.compile(r"(?:^|[.\s_\-])(\d{1,2})x(\d{1,3})(?:[.\s_\-]|$)", re.I)
UA = "PlexWanted/1.0 (local read-only missing-episode helper)"
CLIENT_ID = "plex-wanted-local"
APP_VERSION = "2026.12.14"
# The support link is part of the app, not a setting: everyone who gets a copy sees this one.
# Shown as a plain link (new tab, no referrer, no script). Any donate_url in config.ini is ignored.
SUPPORT_URL = "https://ko-fi.com/celliotth"
SUPPORT_LABEL = "☕ Support on Ko-fi"
# Feedback goes to GitHub Issues only: a plain link (new tab, no referrer). The app never sends anything there.
ISSUES_URL = "https://github.com/CRC-Digital-Cooperative/wanted/issues/new/choose"
ISSUES_LABEL = "💡 Ideas & problems"


def parse_date(s: Any) -> Optional[date]:
    if not s:
        return None
    try:
        return date.fromisoformat(str(s)[:10])
    except ValueError:
        return None


def to_dt(ts: Any) -> Optional[datetime]:
    if ts is None or ts == "":
        return None
    try:
        return datetime.fromtimestamp(int(ts), tz=timezone.utc)
    except (TypeError, ValueError, OSError):
        return None


def now_local_str() -> str:
    return datetime.now().astimezone().strftime("%Y-%m-%d %H:%M")


def norm_title(t: Optional[str]) -> str:
    if not t:
        return ""
    t = t.lower().replace("&", " and ")
    t = re.sub(r"\((?:19|20)\d{2}\)", " ", t)
    t = re.sub(r"[^a-z0-9]+", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    if t.startswith("the "):
        t = t[4:]
    return t


def base_title(t: Optional[str]) -> str:
    t = t or ""
    t = re.sub(r"[\s,:\-]+part\s*(ii|2|1|one|two)\s*$", "", t, flags=re.I)
    t = re.sub(r"[\s,:\-]*\(\s*(part\s*)?(ii|2|1|one|two)\s*\)\s*$", "", t, flags=re.I)
    return norm_title(t)


def is_part_two(name: Optional[str]) -> bool:
    return bool(re.search(r"(part\s*(2|ii|two|1|i|one)|\(\s*[12]\s*\))\s*$", name or "", re.I))


def fmt_code(season: int, number: int) -> str:
    return f"S{int(season):02d}E{int(number):02d}"


_SPACE_CHARS = set("/\\|_")


def clean_title(title: Optional[str]) -> str:
    """Name for copied/exported text: letters (accents too), digits, hyphens.

    Punctuation and symbols are dropped (so "Grey's" -> "Greys",
    "CIA (2026)" -> "CIA 2026"); slashes, pipes and underscores become a
    space. Runs of spaces collapse and the ends are trimmed.
    """
    out = []
    for ch in str(title or ""):
        if ch.isalnum() or ch == "-" or unicodedata.category(ch).startswith("M"):
            out.append(ch)
        elif ch.isspace() or ch in _SPACE_CHARS:
            out.append(" ")
        # anything else (punctuation, symbols, emoji) is dropped
    return re.sub(r"\s+", " ", "".join(out)).strip()


def copy_line(title: Optional[str], season: int, number: int) -> str:
    return f"{clean_title(title)} {fmt_code(season, number)}"


def movie_line(title: Optional[str], year) -> str:
    name = clean_title(title)
    return f"{name} {int(year)}" if year else name


def range_codes(items: list) -> str:
    keys = []
    for it in items:
        if isinstance(it, str):
            m = EP_CODE_RE.search(it)
            if m:
                keys.append((int(m.group(1)), int(m.group(2))))
        else:
            ep = it.get("episode") if "episode" in it else it.get("number")
            keys.append((int(it["season"]), int(ep)))
    keys = sorted(set(keys))
    out = []
    i = 0
    while i < len(keys):
        sn, en = keys[i]
        j = i
        while j + 1 < len(keys) and keys[j + 1][0] == sn and keys[j + 1][1] == keys[j][1] + 1:
            j += 1
        if j - i >= 2:
            out.append(f"S{sn:02d}E{en:02d}–S{sn:02d}E{keys[j][1]:02d}")
        else:
            for k in range(i, j + 1):
                out.append(fmt_code(*keys[k]))
        i = j + 1
    return ", ".join(out)


def find_missing(official_window: list, owned: list) -> list:
    owned_recs = []
    for i, ep in enumerate(owned):
        si, ei = ep.get("parentIndex"), ep.get("index")
        sn = en = None
        try:
            if si not in (0, "0", None) and ei is not None:
                sn, en = int(si), int(ei)
        except (TypeError, ValueError):
            pass
        d = parse_date(ep.get("originallyAvailableAt"))
        owned_recs.append({
            "i": i, "sn": sn, "en": en,
            "title": norm_title(ep.get("title")),
            "base": base_title(ep.get("title")),
            "date": d.isoformat() if d else None,
            "used": False,
        })

    def take(pred):
        for rec in owned_recs:
            if not rec["used"] and pred(rec):
                rec["used"] = True
                return True
        return False

    pending = []
    for e in official_window:
        key_sn, key_en = e["season"], e["number"]
        if take(lambda r, sn=key_sn, en=key_en: r["sn"] == sn and r["en"] == en):
            continue
        pending.append(e)

    still = []
    for e in pending:
        d = parse_date(e.get("airdate"))
        ds = d.isoformat() if d else None
        nt = norm_title(e.get("name"))
        if ds and nt and take(lambda r, nt=nt, ds=ds: r["title"] == nt and r["date"] == ds):
            continue
        still.append(e)

    pending = []
    for e in still:
        d = parse_date(e.get("airdate"))
        ds = d.isoformat() if d else None
        bt = base_title(e.get("name"))
        sn, en = e["season"], e["number"]
        if ds and bt and take(lambda r, bt=bt, ds=ds: r["base"] == bt and r["date"] == ds):
            continue
        if bt and take(lambda r, bt=bt, sn=sn, en=en: r["sn"] == sn and r["base"] == bt and r["en"] in (en - 1, en, en + 1)):
            continue
        pending.append(e)

    still = []
    for e in pending:
        nt = norm_title(e.get("name"))
        sn = e["season"]
        # One owned file per episode: two different episodes that share a title ("Pilot")
        # can't both be covered by the same file.
        if nt and take(lambda r, nt=nt, sn=sn: r["title"] == nt and r["sn"] == sn):
            continue
        still.append(e)
    pending = still

    still = []
    for e in pending:
        bt = base_title(e.get("name"))
        d = parse_date(e.get("airdate"))
        ds = d.isoformat() if d else None
        if is_part_two(e.get("name")) and bt:
            reused = False
            for r in owned_recs:
                if r["base"] != bt:
                    continue
                if r["sn"] is not None and r["sn"] != e["season"]:
                    continue
                if r["en"] is not None and r["en"] not in (e["number"] - 1, e["number"], e["number"] + 1) and r["date"] != ds:
                    continue
                reused = True
                break
            if reused:
                continue
        still.append(e)
    pending = still

    official_left_by_date: Counter = Counter()
    for e in pending:
        d = parse_date(e.get("airdate"))
        if d:
            official_left_by_date[d.isoformat()] += 1
    unused_by_date: Counter = Counter()
    for r in owned_recs:
        if not r["used"] and r["date"]:
            unused_by_date[r["date"]] += 1
    missing = []
    for e in pending:
        d = parse_date(e.get("airdate"))
        ds = d.isoformat() if d else None
        if ds and official_left_by_date[ds] <= unused_by_date[ds] and take(lambda r, ds=ds: r["date"] == ds):
            unused_by_date[ds] -= 1
            official_left_by_date[ds] -= 1
            continue
        missing.append(e)
    return missing


def official_from_tvmaze_eps(eps: list) -> list:
    official = []
    for e in eps or []:
        if e.get("season") in (0, None) or e.get("number") is None:
            continue
        official.append({
            "season": int(e["season"]),
            "number": int(e["number"]),
            "name": e.get("name"),
            "airdate": e.get("airdate") or "",
        })
    return official


def is_active_status(st: Optional[str]) -> bool:
    return (st or "").lower() in ("running", "to be determined", "in development")


def is_ended_status(st: Optional[str]) -> bool:
    return (st or "").lower() in ("ended", "cancelled")


def ids_from_guids(guid_list) -> dict:
    out = {}
    for g in guid_list or []:
        gid = g.get("id") if isinstance(g, dict) else g
        if not gid or not isinstance(gid, str) or "://" not in gid:
            continue
        scheme, rest = gid.split("://", 1)
        out[scheme.lower()] = rest
    return out


def parse_ignore_line(line: str):
    m = IGNORE_RE.match(line.strip())
    if not m:
        return None
    return m.group("title").strip(), int(m.group("season")), int(m.group("episode"))


# ---------------------------------------------------------------------------
# Forgiving title search (2026.12.17): "Always Murder in the building" should still
# find "Only Murders in the Building". Used by both show searches.
# ---------------------------------------------------------------------------
_SEARCH_STOP = {"the", "a", "an", "of", "and", "in", "on", "at", "to", "for", "with", "&"}


def _search_words(text: str) -> list:
    t = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode().lower()
    t = t.replace("'", "").replace("’", "")
    words = re.findall(r"[a-z0-9]+", t)
    # "murders" and "murder" count as the same word
    return [w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w for w in words]


def title_score(query: str, title: str) -> float:
    """Share of the query's words (0..1) that appear in the title. Small words count less."""
    qw = _search_words(query)
    tw = set(_search_words(title))
    if not qw or not tw:
        return 0.0
    total = got = 0.0
    for w in qw:
        weight = 0.3 if w in _SEARCH_STOP else 1.0
        total += weight
        if w in tw:
            got += weight
    return got / total if total else 0.0


def relaxed_queries(query: str, limit: int = 4) -> list:
    """Shorter versions of a query to try when it finds nothing close: each one leaves out a
    single word, so one misspelled or wrong word doesn't sink the search. Longest words are
    kept; at most `limit` versions."""
    words = str(query or "").split()
    if len(words) < 2:
        return []
    out = []
    # Leave out the words most likely to be wrong first: short-ish, non-stopword words.
    order = sorted(range(len(words)), key=lambda i: (words[i].lower() in _SEARCH_STOP, len(words[i])))
    for i in order:
        rest = [w for j, w in enumerate(words) if j != i]
        if sum(1 for w in rest if w.lower() not in _SEARCH_STOP) == 0:
            continue
        q = " ".join(rest)
        if q not in out:
            out.append(q)
        if len(out) >= limit:
            break
    return out
