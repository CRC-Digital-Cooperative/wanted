"""Read-only qBittorrent Web UI client and filename parsing.

Logs in, lists completed items, and (for season packs) reads their file
names. Never adds, deletes, pauses,
or searches. There is no indexer search integration (rssfeed.py only reads a feed's names).
"""
from __future__ import annotations

import http.cookiejar
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request

from .httputil import BlockedHost, build_opener
from .logutil import log_warning
from .util import UA


# Torrent states (qBittorrent Web API v2). Only read, never changed.
STALLED_STATES = {"stalledDL", "error", "missingFiles"}
META_STATES = {"metaDL", "forcedMetaDL"}
DOWNLOADING_STATES = {"downloading", "forcedDL", "queuedDL", "checkingDL", "pausedDL", "stoppedDL"}
META_STUCK_SECONDS = 600   # fetching metadata longer than this counts as stuck


def torrent_kind(t: dict, now: float | None = None) -> str:
    """'done', 'downloading', 'stalled', or '' (ignore).

    Finished torrents (progress 1, e.g. stalledUP / uploading / pausedUP) are 'done',
    whatever their state. Unfinished ones are 'stalled' when stalledDL, error,
    missingFiles, or stuck fetching metadata; 'downloading' when actively in
    the download queue.
    """
    import time as _time
    try:
        prog = float(t.get("progress") or 0)
    except (TypeError, ValueError):
        prog = 0.0
    state = str(t.get("state") or "")
    if prog >= 1:
        return "done"
    if state in STALLED_STATES:
        return "stalled"
    if state in META_STATES:
        try:
            added = float(t.get("added_on") or 0)
        except (TypeError, ValueError):
            added = 0
        now = _time.time() if now is None else now
        return "stalled" if (not added or now - added > META_STUCK_SECONDS) else "downloading"
    if state in DOWNLOADING_STATES:
        return "downloading"
    return ""


_RANK = {"done": 3, "downloading": 2, "stalled": 1}


def _ts(v) -> int:
    try:
        v = int(float(v or 0))
    except (TypeError, ValueError):
        return 0
    return v if v > 0 else 0      # qBit uses -1 / 0 for "never"


def build_hits(items: list, shows: list, files: dict | None = None, now: float | None = None) -> dict:
    """(show_id, season, episode|0|-1) -> {"kind", "name", "progress"}; the best torrent wins (done > downloading > stalled)."""
    hits = {}
    for it in items:
        kind = torrent_kind(it, now)
        if not kind:
            continue
        try:
            prog = max(0.0, min(1.0, float(it.get("progress") or 0)))
        except (TypeError, ValueError):
            prog = 0.0
        for key, name in match_to_shows([it], shows, files).items():
            cur = hits.get(key)
            if cur is None or _RANK[kind] > _RANK[cur["kind"]] or (
                    kind == cur["kind"] and prog > cur["progress"]):
                hits[key] = {"kind": kind, "name": name, "progress": prog,
                             # kept for later features (e.g. "stalled for 2+ days")
                             "added_on": _ts(it.get("added_on")), "completion_on": _ts(it.get("completion_on")),
                             "last_activity": _ts(it.get("last_activity")), "state": str(it.get("state") or "")}
    return hits


def list_completed(cfg) -> list:
    """All torrents (finished and unfinished); the name is kept for older callers."""
    return list_torrents(cfg)


def login_ok(status: int, text: str) -> bool:
    """qBittorrent 5.x answers a good login with 204 and no body; older versions answer
    200 with "Ok." (and 200 with "Fails." for a wrong password)."""
    body = (text or "").strip().lower()
    if body in ("ok.", "ok"):
        return True
    if body.startswith("fails"):
        return False
    return status == 204


def list_torrents(cfg) -> list:
    return list_torrents_checked(cfg)[0]


def list_torrents_checked(cfg):
    """(items, ok). ok False means qBittorrent couldn't be read, which is not the same as "no torrents":
    the refresh then keeps each episode's last known download status."""
    if getattr(cfg, "no_qbit", False) or not getattr(cfg, "qbit_enabled", True):
        return [], True
    jar = http.cookiejar.CookieJar()
    opener = build_opener(cfg, cookie_jar=jar)
    login_url = cfg.qbit_url + "/api/v2/auth/login"
    # Official API uses POST so the password is not placed in the URL.
    body = urllib.parse.urlencode(
        {"username": cfg.qbit_user, "password": cfg.qbit_password}
    ).encode()
    req = urllib.request.Request(login_url, data=body, method="POST", headers={"User-Agent": UA})
    try:
        with opener.open(req, timeout=20) as resp:
            if not login_ok(resp.status, resp.read().decode(errors="replace")):
                return [], False
    except BlockedHost as e:
        log_warning(f"qBittorrent: {e}")
        return [], False
    except (urllib.error.URLError, OSError, ValueError):
        return [], False
    info_url = cfg.qbit_url + "/api/v2/torrents/info"     # read-only GET; no filter so stalled ones are seen
    req = urllib.request.Request(info_url, headers={"User-Agent": UA})
    try:
        with opener.open(req, timeout=30) as resp:
            data = json.loads(resp.read().decode())
            items = data if isinstance(data, list) else []
    except BlockedHost as e:
        log_warning(f"qBittorrent: {e}")
        return [], False
    except (urllib.error.URLError, OSError, ValueError, json.JSONDecodeError):
        return [], False
    try:
        files = fetch_file_lists(cfg, items, opener)
        for it in items:
            h = (it.get("hash") or "").lower()
            if h in files:
                it["_files"] = files[h]
    except Exception:
        pass
    return items, True


def check_app(cfg, timeout: int = 8):
    """Log in and GET /api/v2/app/version. Returns (ok, detail, error)."""
    jar = http.cookiejar.CookieJar()
    opener = build_opener(cfg, cookie_jar=jar)
    login_url = cfg.qbit_url + "/api/v2/auth/login"
    body = urllib.parse.urlencode(
        {"username": cfg.qbit_user, "password": cfg.qbit_password}
    ).encode()
    req = urllib.request.Request(login_url, data=body, method="POST", headers={"User-Agent": UA})
    try:
        with opener.open(req, timeout=timeout) as resp:
            if not login_ok(resp.status, resp.read().decode(errors="replace")):
                return False, "", "Login was not accepted."
    except BlockedHost:
        return False, "", "Blocked host"
    except (urllib.error.URLError, OSError, ValueError) as e:
        return False, "", type(e).__name__
    req = urllib.request.Request(cfg.qbit_url + "/api/v2/app/version", headers={"User-Agent": UA})
    try:
        with opener.open(req, timeout=timeout) as resp:
            ver = resp.read().decode(errors="replace").strip().strip('"')
            if resp.status != 200:
                return False, "", f"Unexpected response ({resp.status})."
            return True, (f"v{ver.lstrip('v')}" if ver else "Connected"), None
    except BlockedHost:
        return False, "", "Blocked host"
    except (urllib.error.URLError, OSError, ValueError) as e:
        return False, "", type(e).__name__


VIDEO_EXT = (".mkv", ".mp4", ".avi", ".m4v", ".ts", ".wmv", ".mov", ".webm")
_SEP = r"[.\s_\-\[\]()]"
# S01E01, S01E01E02, S01E01-E03, S01E01-03
# A range end can't be a resolution: "S01E01-720p" is episode 1, not 1 to 720.
EP_MULTI_RE = re.compile(r"(?<![a-z0-9])s(\d{1,2})[.\s_\-]?e(\d{1,3})((?:[.\s_\-]?(?:e|-e?)\d{1,3}(?![0-9]|[pi](?![a-z])))*)(?![0-9])", re.I)
EP_X_RE = re.compile(r"(?<![a-z0-9])(\d{1,2})x(\d{2,3})(?![0-9])", re.I)
# S01, S01-S03, S01-03 (no episode after)
SEASON_RE = re.compile(r"(?<![a-z0-9])s(\d{1,2})(?:[.\s_\-]*(?:-|to)[.\s_\-]*s?(\d{1,2}))?(?![0-9]|[.\s_\-]?e\d)", re.I)
# Season 1, Season 1-3, Seasons 1 to 3
SEASON_WORD_RE = re.compile(r"(?<![a-z0-9])seasons?[.\s_\-]*(\d{1,2})(?:[.\s_\-]*(?:-|to|&|and)[.\s_\-]*(\d{1,2}))?(?![0-9])", re.I)
COMPLETE_RE = re.compile(r"(?<![a-z0-9])(?:complete(?:[.\s_\-]series)?|the[.\s_\-]complete)(?![a-z])", re.I)
YEAR_RE = re.compile(r"^(?:19|20)\d{2}$")
QUALITY_RE = re.compile(r"(?<![a-z0-9])(?:480p|576p|720p|1080p|2160p|4k|uhd|web[.\-_ ]?dl|webrip|web|bluray|blu[.\-_ ]?ray|bdrip|brrip|hdtv|dvdrip|x26[45]|h[.\s]?26[45]|hevc|10bit|amzn|nf|dsnp|hmax|atvp|pcok|ddp?5[.\s]?1|aac|proper|repack)(?![a-z0-9])", re.I)


def norm_tokens(text: str) -> list:
    """Lowercase words: dots/underscores are spaces, & is 'and', apostrophes vanish, other punctuation splits."""
    t = (text or "").lower().replace("&", " and ")
    t = re.sub(r"['’`]", "", t)
    t = re.sub(r"[^a-z0-9]+", " ", t)
    return t.split()


def _expand_multi(sn: int, first: int, rest: str) -> list:
    eps = [first]
    for m in re.finditer(r"(-)?\s*e?(\d{1,3})", rest or "", re.I):
        n = int(m.group(2))
        if m.group(1) and n > eps[-1]:          # a range like E01-E03 or E01-03
            eps.extend(range(eps[-1] + 1, n + 1))
        elif n not in eps:
            eps.append(n)
    return [(sn, e) for e in eps if 0 < e < 1000]


def parse_episodes(text: str) -> list:
    out = []
    for m in EP_MULTI_RE.finditer(text):
        out.extend(_expand_multi(int(m.group(1)), int(m.group(2)), m.group(3)))
    if not out:
        for m in EP_X_RE.finditer(text):
            out.append((int(m.group(1)), int(m.group(2))))
    seen, uniq = set(), []
    for x in out:
        if x not in seen:
            seen.add(x)
            uniq.append(x)
    return uniq


def parse_seasons(text: str) -> set:
    seasons = set()
    for rx in (SEASON_RE, SEASON_WORD_RE):
        for m in rx.finditer(text):
            a = int(m.group(1))
            b = int(m.group(2)) if m.group(2) else a
            if b < a:
                a, b = b, a
            if b - a <= 50:
                seasons.update(range(a, b + 1))
    return seasons


def parse_release_name(name: str) -> dict:
    """Split a release name into title words, year, episodes, season packs.

    Returns {"title": [...tokens], "year": int|None, "episodes": [(s,e)],
             "seasons": {s,...}, "complete": bool}
    """
    raw = re.sub(r"^\s*\[[^\]]+\]\s*", "", name or "")   # leading [group]
    raw = re.sub(r"\.(mkv|mp4|avi|m4v|ts|wmv|mov|webm)$", "", raw, flags=re.I)
    episodes = parse_episodes(raw)
    seasons = set() if episodes else parse_seasons(raw)
    complete = bool(COMPLETE_RE.search(raw))
    # Title = everything before the first season/episode/complete/quality marker.
    cut = len(raw)
    for rx in (EP_MULTI_RE, EP_X_RE, SEASON_RE, SEASON_WORD_RE, COMPLETE_RE, QUALITY_RE):
        m = rx.search(raw)
        if m and m.start() < cut:
            cut = m.start()
    tokens = norm_tokens(raw[:cut])
    year = None
    if len(tokens) > 1 and YEAR_RE.match(tokens[-1]):
        year = int(tokens[-1])
        tokens = tokens[:-1]
    return {"title": tokens, "year": year, "episodes": episodes, "seasons": seasons, "complete": complete}


def _show_keys(title: str) -> set:
    """Ways a release can name this show: with and without '(2026)', with and without a leading 'the'."""
    keys = set()
    t = title or ""
    base = re.sub(r"\s*\((?:19|20)\d{2}\)\s*$", "", t)
    for v in {t, base}:
        toks = tuple(norm_tokens(v))
        if toks:
            keys.add(toks)
            if toks[0] == "the" and len(toks) > 1:
                keys.add(toks[1:])
    return keys


def _show_year(title: str, year=None):
    m = re.search(r"\(((?:19|20)\d{2})\)\s*$", title or "")
    return int(m.group(1)) if m else (int(year) if year else None)


def match_show(parsed: dict, shows: list):
    """Whole-title match only: 'Digman!' is never 'Dig'."""
    toks = tuple(parsed["title"])
    if not toks:
        return None
    cands = [toks]
    if toks[0] == "the" and len(toks) > 1:
        cands.append(toks[1:])
    if parsed["year"]:
        cands.append(toks + (str(parsed["year"]),))   # shows literally named e.g. "Doctor Who 2005"
    hits = []
    for s in shows:
        keys = s.get("_keys")
        if keys is None:
            keys = s["_keys"] = _show_keys(s["title"])
        if any(c in keys for c in cands):
            hits.append(s)
    if parsed["year"]:
        # A show whose known year differs is a different show ("Dig.2015" isn't "Dig (2026)"),
        # unless the year is part of its actual name ("Doctor Who 2005").
        named = toks + (str(parsed["year"]),)
        hits = [s for s in hits if named in s["_keys"]
                or _show_year(s["title"], s.get("year")) in (None, parsed["year"])]
    if len(hits) > 1 and parsed["year"]:
        same = [s for s in hits if _show_year(s["title"], s.get("year")) == parsed["year"]]
        hits = same or hits
    if len(hits) > 1:
        # Prefer the one in Plex, then the lowest id; ambiguous titles without a year stay unmatched.
        inplex = [s for s in hits if s.get("in_plex")]
        hits = inplex if len(inplex) == 1 else hits
    return hits[0]["id"] if len(hits) == 1 else None


def match_to_shows(items: list, shows: list, files: dict | None = None, copy: bool = True) -> dict:
    """Map completed torrents onto (show_id, season, episode).

    A season pack is (show_id, season, 0); a 'Complete' pack with no season is
    (show_id, -1, 0), meaning every season. When the torrent's file list is
    known, SxxEyy found in the file names is used instead of the pack guess.
    """
    files = files or {}
    if copy:
        shows = [dict(s) for s in shows]
    hits = {}
    for item in items:
        name = item.get("name") or ""
        parsed = parse_release_name(name)
        sid = match_show(parsed, shows)
        if not sid:
            continue
        from_files = []
        for f in files.get(item.get("hash") or "", []) or []:
            base = f.replace("\\", "/").split("/")[-1]
            if not base.lower().endswith(VIDEO_EXT) or re.search(r"(?<![a-z])sample(?![a-z])", base, re.I):
                continue
            from_files.extend(parse_episodes(base))
            if not parse_episodes(base):
                # Folder-per-season layouts: "Season 1/01 - Pilot.mkv"
                folder_seasons = parse_seasons(f)
                m = re.match(r"^(\d{1,3})(?![0-9])", base)
                if len(folder_seasons) == 1 and m:
                    from_files.append((next(iter(folder_seasons)), int(m.group(1))))
        if from_files:
            for sn, en in from_files:
                hits[(sid, sn, en)] = name
        elif parsed["episodes"]:
            for sn, en in parsed["episodes"]:
                hits[(sid, sn, en)] = name
        elif parsed["seasons"]:
            for sn in parsed["seasons"]:
                hits[(sid, sn, 0)] = name
        elif parsed["complete"]:
            hits[(sid, -1, 0)] = name
    return hits


def needs_file_list(item: dict) -> bool:
    """Only packs and folders without an episode code in the name need their file list."""
    p = parse_release_name(item.get("name") or "")
    return bool(p["title"]) and (not p["episodes"] or len(p["episodes"]) > 1)


FILE_CACHE_DAYS = 7


def fetch_file_lists(cfg, items: list, opener=None, cache_path=None) -> dict:
    """GET /api/v2/torrents/files?hash=… (read-only), cached per hash on disk.

    Completed torrents don't change, so each hash is asked for once.
    """
    import os
    from .db import DATA_DIR
    cache_path = cache_path or (DATA_DIR / "cache" / "qbit_files.json")
    try:
        cache = json.loads(open(cache_path, encoding="utf-8").read())
        if not isinstance(cache, dict):
            cache = {}
    except (OSError, ValueError):
        cache = {}
    out, changed = {}, False
    src = (getattr(cfg, "qbit_url", "") or "").rstrip("/")
    now = time.time()
    for item in items:
        h = (item.get("hash") or "").lower()
        if not re.fullmatch(r"[0-9a-f]{32,64}", h) or not needs_file_list(item):
            continue
        ent = cache.get(h)
        # Entries are tied to this qBittorrent and re-checked weekly (files can be renamed).
        same_src = isinstance(ent, dict) and ent.get("src") == src and isinstance(ent.get("names"), list)
        if same_src and now - float(ent.get("t") or 0) < FILE_CACHE_DAYS * 86400:
            out[h] = ent["names"]
            continue
        # An expired entry from this same qBittorrent is still better than guessing from the pack name.
        stale = ent["names"] if same_src else None
        if opener is None:
            if stale is not None:
                out[h] = stale
            continue
        req = urllib.request.Request(cfg.qbit_url + "/api/v2/torrents/files?hash=" + urllib.parse.quote(h),
                                     headers={"User-Agent": UA})
        try:
            with opener.open(req, timeout=20) as resp:
                data = json.loads(resp.read().decode())
        except (BlockedHost, urllib.error.URLError, OSError, ValueError):
            if stale is not None:
                out[h] = stale   # keep the last known file list rather than treating the pack as complete
            continue
        names = [d.get("name") for d in data if isinstance(d, dict) and d.get("name")] if isinstance(data, list) else []
        out[h] = names
        cache[h] = {"names": names, "t": now, "src": src}
        changed = True
    if changed:
        try:
            os.makedirs(os.path.dirname(cache_path), exist_ok=True)
            # keep only hashes that are still in qBittorrent
            live = {(i.get("hash") or "").lower() for i in items}
            cache = {k: v for k, v in cache.items() if k in live}
            tmp = str(cache_path) + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(cache, f)
            os.replace(tmp, cache_path)
        except OSError:
            pass
    return {k: v for k, v in out.items()}
