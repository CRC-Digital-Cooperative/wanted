"""Read-only Plex client. Token is sent in a header and never logged or written."""
from __future__ import annotations

import urllib.request
from typing import Optional

from .config import plex_pair
from .httputil import http_json, opener_for
from .util import CLIENT_ID, UA, ids_from_guids


def plex_get(cfg, path: str, timeout: int = 90) -> dict:
    base, token = plex_pair(cfg)
    if not token:
        raise RuntimeError("No Plex token yet. Add it under Settings.")
    opener = opener_for(cfg)
    headers = {
        "X-Plex-Token": token,
        "X-Plex-Client-Identifier": CLIENT_ID,
        "Accept": "application/json",
        "X-Plex-Language": "en",
        "User-Agent": UA,
    }
    url = base.rstrip("/") + path
    _status, data = http_json(url, opener, headers, timeout=timeout)
    return data if isinstance(data, dict) else {}


def plex_bytes(cfg, path: str, timeout: int = 60) -> Optional[bytes]:
    base, token = plex_pair(cfg)
    if not token:
        return None
    opener = opener_for(cfg)
    headers = {
        "X-Plex-Token": token,
        "X-Plex-Client-Identifier": CLIENT_ID,
        "User-Agent": UA,
    }
    url = base.rstrip("/") + path
    req = urllib.request.Request(url, headers=headers)
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.read()
    except Exception:
        return None


def plex_paginate(cfg, path: str, page: int = 200, delay: float = 0.08) -> list:
    import time
    items = []
    start = 0
    total = None
    sep = "&" if "?" in path else "?"
    while True:
        url = f"{path}{sep}X-Plex-Container-Start={start}&X-Plex-Container-Size={page}&includeGuids=1"
        data = plex_get(cfg, url)
        mc = data.get("MediaContainer") or {}
        batch = mc.get("Metadata") or []
        if total is None:
            total = mc.get("totalSize") if mc.get("totalSize") is not None else mc.get("size")
        items.extend(batch)
        start += len(batch)
        if not batch:
            break
        if total is not None and start >= int(total):
            break
        time.sleep(delay)
    return items


def list_show_sections(dirs) -> list:
    return [d for d in dirs if d.get("type") == "show" and d.get("title")]


def select_show_sections(dirs, configured) -> dict:
    """Match configured library names, or fall back to every TV section."""
    show_dirs = list_show_sections(dirs)
    found = [d.get("title") for d in show_dirs]
    wanted = [str(n).strip() for n in (configured or []) if str(n).strip()]
    used, fallback, warning = [], False, ""
    missing = []
    if wanted:
        titles = {d.get("title"): d for d in show_dirs}
        lower = {(d.get("title") or "").lower(): d for d in show_dirs}
        used_names = []   # configured order, unique; exact name first, then any case
        for n in wanted:
            hit = titles.get(n) or lower.get(n.lower())
            if not hit:
                missing.append(n)
            elif hit.get("title") not in used_names:
                used_names.append(hit.get("title"))
        used = [d for d in show_dirs if d.get("title") in set(used_names)]
    if used and missing:
        # Some configured libraries are gone (renamed?): say so instead of dropping them quietly.
        warning = ("No Plex libraries named " + ", ".join(missing) + ". Using: "
                   + ", ".join(d.get("title") for d in used) + ".")
    if not used:
        used = show_dirs
        fallback = bool(wanted)
        if not show_dirs:
            warning = "No TV libraries were found on this Plex server."
        elif wanted:
            warning = (
                "No Plex libraries named "
                + ", ".join(wanted)
                + ". Using all TV libraries instead: "
                + (", ".join(found) if found else "(none found)")
                + "."
            )
    return {
        "sections": used,
        "found": found,
        "used": [d.get("title") for d in used],
        "configured": wanted,
        "fallback": fallback,
        "warning": warning,
    }


def dump_libraries(cfg, progress=lambda m, **k: None):
    progress("Reading Plex libraries…")
    sections_raw = plex_get(cfg, "/library/sections")
    dirs = (sections_raw.get("MediaContainer") or {}).get("Directory") or []
    choice = select_show_sections(dirs, getattr(cfg, "libraries", []))
    shows, episodes = [], []
    used = choice["sections"]
    for i, d in enumerate(used, 1):
        sid, title = d.get("key"), d.get("title")
        progress(f"Reading shows from {title} ({i}/{len(used)})…", current=i, total=len(used))
        raw = plex_paginate(cfg, f"/library/sections/{sid}/all")
        for m in raw:
            ext = ids_from_guids(m.get("Guid"))
            shows.append({
                "ratingKey": str(m.get("ratingKey") or ""),
                "title": m.get("title") or "Unknown",
                "year": m.get("year"),
                "library": title,
                "addedAt": m.get("addedAt"),
                "leafCount": m.get("leafCount"),
                "viewedLeafCount": m.get("viewedLeafCount"),
                "lastViewedAt": m.get("lastViewedAt"),
                "thumb": m.get("thumb") or "",
                "imdb": ext.get("imdb"),
                "tvdb": ext.get("tvdb") or ext.get("thetvdb"),
                "tmdb": ext.get("tmdb"),
                "userRating": m.get("userRating"),
                "genres": genre_tags(m),
            })
        progress(f"Reading episodes from {title} ({len(shows)} shows so far)…")
        raw = plex_paginate(cfg, f"/library/sections/{sid}/all?type=4")
        for m in raw:
            episodes.append({
                "grandparentRatingKey": str(m.get("grandparentRatingKey") or ""),
                "title": m.get("title"),
                "index": m.get("index"),
                "parentIndex": m.get("parentIndex"),
                "originallyAvailableAt": m.get("originallyAvailableAt"),
                "addedAt": m.get("addedAt"),
                "duration": ms_to_s(m.get("duration")),
                "viewCount": m.get("viewCount"),
                "lastViewedAt": m.get("lastViewedAt"),
            })
    return shows, episodes, choice


def ms_to_s(v):
    """Plex durations are milliseconds."""
    try:
        n = int(v)
    except (TypeError, ValueError):
        return None
    return n // 1000 if n > 0 else None


def genre_tags(m) -> list:
    return [str(g.get("tag")) for g in (m.get("Genre") or []) if isinstance(g, dict) and g.get("tag")][:6]


def list_accounts(cfg) -> list:
    """Plex accounts that have used this server (owner, Home and managed users). Read-only."""
    data = plex_get(cfg, "/accounts", timeout=30)
    out = []
    for a in (data.get("MediaContainer") or {}).get("Account") or []:
        try:
            aid = int(a.get("id"))
        except (TypeError, ValueError):
            continue
        name = str(a.get("name") or "").strip()
        if aid <= 0 or not name:
            continue
        out.append({"id": aid, "name": name})
    return out


def _key_num(v) -> str:
    v = str(v or "")
    tail = v.rstrip("/").rsplit("/", 1)[-1]
    return tail if tail.isdigit() else ""


def history_rows(items) -> list:
    """Collapse Plex history entries to one row per show (episodes) or movie, newest view kept."""
    best = {}
    for h in items or []:
        typ = h.get("type")
        try:
            ts = int(h.get("viewedAt") or 0)
        except (TypeError, ValueError):
            ts = 0
        if not ts:
            continue
        if typ == "episode":
            rk = str(h.get("grandparentRatingKey") or "") or _key_num(h.get("grandparentKey"))
            kind, title = "show", h.get("grandparentTitle") or ""
        elif typ == "movie":
            rk = str(h.get("ratingKey") or "") or _key_num(h.get("key"))
            kind, title = "movie", h.get("title") or ""
        else:
            continue
        if not rk:
            continue
        k = (kind, rk)
        if k not in best or ts > best[k]["viewed_at"]:
            best[k] = {"kind": kind, "rating_key": rk, "title": title, "viewed_at": ts}
    return sorted(best.values(), key=lambda r: -r["viewed_at"])


def history_episodes(items) -> list:
    """Episode-level views: [{show_rk, season, episode, viewed_at, duration}] (newest view per episode)."""
    best = {}
    for h in items or []:
        if h.get("type") != "episode":
            continue
        try:
            ts = int(h.get("viewedAt") or 0)
            si, ei = int(h.get("parentIndex")), int(h.get("index"))
        except (TypeError, ValueError):
            continue
        rk = str(h.get("grandparentRatingKey") or "") or _key_num(h.get("grandparentKey"))
        if not ts or not rk:
            continue
        k = (rk, si, ei)
        if k not in best or ts > best[k]["viewed_at"]:
            best[k] = {"show_rk": rk, "season": si, "episode": ei, "viewed_at": ts, "duration": ms_to_s(h.get("duration"))}
    return list(best.values())


def _history_items(cfg, account_id: int, limit: int) -> list:
    path = (f"/status/sessions/history/all?sort=viewedAt:desc&accountID={int(account_id)}"
            f"&X-Plex-Container-Start=0&X-Plex-Container-Size={int(limit)}")
    data = plex_get(cfg, path, timeout=60)
    return (data.get("MediaContainer") or {}).get("Metadata") or []


def watch_history(cfg, account_id: int, limit: int = 400) -> list:
    """Recent views for one Plex account (GET /status/sessions/history/all). Read-only."""
    return history_rows(_history_items(cfg, account_id, limit))


def watch_history_detail(cfg, account_id: int, limit: int = 1000) -> tuple:
    """(per-title rows, per-episode rows) from one read of the account's history."""
    items = _history_items(cfg, account_id, limit)
    return history_rows(items), history_episodes(items)
