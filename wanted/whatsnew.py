"""What's new: new shows and new seasons that premiered in the last 3 months, TV and streaming.

Built from TVmaze's day-by-day schedules (broadcast + web), the same requests "What's on"
already makes: only a date and a country are sent. From each day only the premieres are kept
(episode 1 of any season). A day more than two days old never changes, so its premieres are
saved once in data/cache/whatsnew/ and never fetched again: after the first build, each
refresh only asks for the last few days.

The first build is about 180 requests, so it runs in a background thread and the page polls.
"""
from __future__ import annotations

import json
import re
import threading
import time
from datetime import date, timedelta
from typing import Optional

from .db import DATA_DIR, db
from .util import parse_date

DAYS = 90
FINAL_AFTER_DAYS = 2          # schedules older than this don't change any more
FRESH_SECONDS = 6 * 3600      # rebuild at most every 6 hours unless forced
SKIP_TYPES = {"News", "Talk Show", "Sports", "Award Show"}
CACHE = DATA_DIR / "cache" / "whatsnew"

_LOCK = threading.Lock()
_STATE = {"payload": None, "at": 0.0, "key": "", "building": False, "done": 0, "total": 0, "error": None}


# ---------------------------------------------------------------------------
# service names: TVmaze channel names vs the services ticked in Settings (TMDB names)
# ---------------------------------------------------------------------------
_SERVICE_KEYS = (
    ("netflix", "netflix"), ("prime video", "prime"), ("amazon", "prime"), ("freevee", "prime"),
    ("disney", "disney"), ("hulu", "hulu"), ("apple tv", "apple"), ("hbo", "max"),
    ("paramount", "paramount"), ("peacock", "peacock"), ("starz", "starz"), ("showtime", "showtime"),
    ("amc", "amc"), ("crunchyroll", "crunchyroll"), ("tubi", "tubi"), ("pluto", "pluto"),
    ("hallmark", "hallmark"), ("britbox", "britbox"), ("acorn", "acorn"), ("mgm", "mgm"),
    ("discovery", "discovery"), ("youtube", "youtube"), ("roku", "roku"), ("shudder", "shudder"),
)


def service_key(name: str) -> str:
    """'Disney Plus' and 'Disney+' -> 'disney'; 'Max', 'HBO Max' and 'HBO' -> 'max'."""
    n = re.sub(r"\s+", " ", str(name or "").lower().replace("+", " plus ")).strip()
    if not n:
        return ""
    if n == "max" or n.startswith("max ") or n.endswith(" max"):
        return "max"
    for needle, key in _SERVICE_KEYS:
        if needle in n:
            return key
    return re.sub(r"[^a-z0-9]+", "", n)


def my_service_keys(cfg) -> set:
    ticked = [int(x) for x in getattr(cfg, "streaming_services", []) or []]
    if not ticked:
        return set()
    from . import streaming as ST
    names = dict(ST.FALLBACK_PROVIDERS)
    try:
        names.update({r["id"]: r["name"] for r in ST.catalog(cfg)})
    except Exception:
        pass
    return {service_key(names[i]) for i in ticked if names.get(i)} - {""}


# ---------------------------------------------------------------------------
# premieres per day
# ---------------------------------------------------------------------------
def _cache_path(country: str, iso: str):
    CACHE.mkdir(parents=True, exist_ok=True)
    return CACHE / f"premieres-{re.sub(r'[^A-Za-z]', '', country) or 'US'}-{iso}.json"


def _premiere_row(rec: dict, source: str) -> Optional[dict]:
    if not isinstance(rec, dict):
        return None
    show = rec.get("show")
    if not show and isinstance(rec.get("_embedded"), dict):
        show = rec["_embedded"].get("show")
    if not isinstance(show, dict) or not show.get("id"):
        return None
    try:
        season, number = int(rec.get("season")), int(rec.get("number"))
    except (TypeError, ValueError):
        return None
    if number != 1 or season < 1:
        return None
    net = show.get("network") if isinstance(show.get("network"), dict) else {}
    web = show.get("webChannel") if isinstance(show.get("webChannel"), dict) else {}
    chan = net or web or {}
    image = show.get("image") if isinstance(show.get("image"), dict) else {}
    return {
        "tvmaze_id": int(show["id"]),
        "title": str(show.get("name") or "")[:200],
        "season": season,
        "airdate": str(rec.get("airdate") or "")[:10],
        "network": str(chan.get("name") or "")[:60],
        "is_streaming": bool(web.get("name")) and not net.get("name"),
        "broadcast": bool(net.get("name")),
        "chan_country": ((chan.get("country") or {}).get("code") or "") if isinstance(chan.get("country"), dict) else "",
        "type": str(show.get("type") or ""),
        "language": str(show.get("language") or ""),
        "genres": [g for g in (show.get("genres") or []) if g][:4],
        "premiered": str(show.get("premiered") or "")[:10],
        "weight": int(show.get("weight") or 0),
        "image_url": image.get("medium") or image.get("original") or "",
        "imdb": ((show.get("externals") or {}).get("imdb") or ""),
        "source": source,
    }


def premieres_for_day(tv, day: date, country: str, today: date, force: bool = False) -> tuple:
    """(premieres, ok). Finished days come from the saved file when there is one."""
    iso = day.isoformat()
    final = (today - day).days > FINAL_AFTER_DAYS
    path = _cache_path(country, iso)
    if final and path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8")), True
        except Exception:
            pass
    out, seen, ok = [], set(), True
    web = getattr(tv, "schedule_web_all", None) or tv.schedule_web
    for source, fetch in (("broadcast", tv.schedule), ("web", web)):
        rows, err = fetch(day, country=country, force=force and not final)
        if err and not rows:
            ok = False
        for rec in rows or []:
            r = _premiere_row(rec, source)
            if r and (r["tvmaze_id"], r["season"]) not in seen:
                seen.add((r["tvmaze_id"], r["season"]))
                out.append(r)
    if final and ok:
        try:
            path.write_text(json.dumps(out), encoding="utf-8")
        except Exception:
            pass
    return out, ok


def _prune(country: str, oldest: date) -> None:
    try:
        for p in CACHE.glob("premieres-*.json"):
            m = re.search(r"(\d{4}-\d{2}-\d{2})\.json$", p.name)
            if m and m.group(1) < (oldest - timedelta(days=30)).isoformat():
                p.unlink()
    except Exception:
        pass


# ---------------------------------------------------------------------------
# build
# ---------------------------------------------------------------------------
def _keep(r: dict, country: str) -> bool:
    if r.get("type") in SKIP_TYPES:
        return False
    # Broadcast schedules are already the configured country's. For web shows keep the
    # country's own services and global ones (Netflix has no country on TVmaze).
    cc = (r.get("chan_country") or "").upper()
    return not cc or cc == country.upper() or r.get("source") == "broadcast"


def build(cfg, tv, progress=lambda done, total: None, force: bool = False, today: Optional[date] = None) -> dict:
    country = (getattr(cfg, "schedule_country", "US") or "US").upper()
    today = today or date.today()
    days = [today - timedelta(days=i) for i in range(DAYS, -1, -1)]
    by_show, failed = {}, 0
    for n, day in enumerate(days, 1):
        rows, ok = premieres_for_day(tv, day, country, today, force=force)
        if not ok:
            failed += 1
        for r in rows:
            if not _keep(r, country):
                continue
            cur = by_show.get(r["tvmaze_id"])
            if cur is None or (r["airdate"], r["season"]) > (cur["airdate"], cur["season"]):
                by_show[r["tvmaze_id"]] = r
        progress(n, len(days))
    _prune(country, days[0])
    rows = []
    for r in by_show.values():
        first = parse_date(r["premiered"])
        if r["season"] == 1 and first and first < days[0]:
            continue   # a season 1 episode 1 of an older show is a re-run listing, not news
        rows.append(dict(r, kind="new" if r["season"] == 1 else "season"))
    rows.sort(key=lambda r: (r["airdate"], r["weight"]), reverse=True)
    error = None
    if not rows and failed:
        error = "Couldn’t reach TVmaze for the last 3 months of premieres. Check this computer’s internet connection, then retry."
    return {"country": country, "today": today.isoformat(), "since": days[0].isoformat(), "shows": rows,
            "failed": failed, "days": len(days), "error": error}


HIDE_KINDS = ("networks", "genres", "languages")


def _hidden_path():
    from . import db as D        # read at call time, so WANTED_DATA_DIR / tests apply
    return D.DATA_DIR / "whatsnew_hidden.json"


def hidden() -> dict:
    """Networks, genres and languages the household hid from What's new."""
    try:
        data = json.loads(_hidden_path().read_text(encoding="utf-8"))
    except Exception:
        data = {}
    return {k: sorted({str(x)[:60] for x in (data.get(k) or []) if str(x).strip()}) for k in HIDE_KINDS}


def set_hidden(kind: str, value: str, hide: bool) -> dict:
    kind = {"network": "networks", "genre": "genres", "language": "languages"}.get(kind, kind)
    if kind not in HIDE_KINDS:
        raise ValueError("Pick a network, genre or language.")
    value = str(value or "").strip()[:60]
    if not value:
        raise ValueError("Pick a network, genre or language.")
    with _LOCK:
        cur = hidden()
        items = set(cur[kind])
        if hide:
            items.add(value)
        else:
            items.discard(value)
        cur[kind] = sorted(items)[:300]
        p = _hidden_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(cur), encoding="utf-8")
        tmp.replace(p)
    return cur


def _facets(rows: list) -> dict:
    """What the list covers: each network/service, genre and language with how many shows."""
    out = {}
    for key, field in (("networks", "network"), ("genres", "genres"), ("languages", "language")):
        counts = {}
        for r in rows:
            vals = r.get(field) or []
            for v in (vals if isinstance(vals, list) else [vals]):
                if v:
                    counts[v] = counts.get(v, 0) + 1
        out[key] = [{"name": k, "count": n} for k, n in sorted(counts.items(), key=lambda x: (-x[1], x[0].lower()))]
    return out


def _decorate(cfg, payload: dict) -> dict:
    """Library, Tracked and My services marks, from the local DB (no network)."""
    from .whatson import _library_maps
    with db() as conn:
        by_tvmaze, by_imdb, _ = _library_maps(conn)
    mine = my_service_keys(cfg)
    cable = bool(getattr(cfg, "streaming_cable", False))
    images = bool(getattr(cfg, "schedule_images", True))
    shows = []
    for r in payload.get("shows") or []:
        local = by_tvmaze.get(r["tvmaze_id"]) or (by_imdb.get(str(r.get("imdb") or "").lower()) if r.get("imdb") else None)
        on_mine = (service_key(r.get("network")) in mine) or (cable and r.get("broadcast"))
        row = {k: v for k, v in r.items() if k not in ("image_url", "chan_country", "source", "imdb")}
        row.update(show_id=local["id"] if local else None, in_plex=bool(local and local["in_plex"]),
                   tracked=bool(local and local["track"]), mine=bool(on_mine), has_poster=bool(images and r.get("image_url")))
        shows.append(row)
    return dict(payload, shows=shows, services=bool(mine or cable), facets=_facets(shows), hidden=hidden())


def _run(cfg, tv, key: str, force: bool) -> None:
    def prog(done, total):
        _STATE.update(done=done, total=total)
    try:
        payload = build(cfg, tv, progress=prog, force=force)
        try:
            from .whatson import _save_image_index
            with_images = [r for r in payload["shows"] if r.get("image_url")]
            if with_images:
                _save_image_index(with_images)
        except Exception:
            pass
        with _LOCK:
            if not payload.get("error"):
                _STATE.update(payload=payload, at=time.time(), key=key, error=None)
            else:
                _STATE.update(error=payload["error"])
    except Exception as e:
        from .logutil import log_exception
        log_exception("What's new build failed", e, cfg)
        with _LOCK:
            _STATE.update(error="Couldn’t load the last 3 months of premieres. Try again in a minute.")
    finally:
        with _LOCK:
            _STATE["building"] = False


def _key(cfg) -> str:
    return f"{(getattr(cfg, 'schedule_country', 'US') or 'US').upper()}:{date.today().isoformat()}"


def get(cfg, tv, force: bool = False) -> dict:
    """The current list, or the last one plus build progress while a new one is being made."""
    key = _key(cfg)
    with _LOCK:
        fresh = _STATE["payload"] and _STATE["key"] == key and time.time() - _STATE["at"] < FRESH_SECONDS
        if (force or not fresh) and not _STATE["building"] and tv is not None:
            _STATE.update(building=True, done=0, total=DAYS + 1, error=None)
            threading.Thread(target=_run, args=(cfg, tv, key, force), daemon=True, name="whats-new").start()
        payload = _STATE["payload"] or {"shows": [], "since": (date.today() - timedelta(days=DAYS)).isoformat()}
        status = {"building": _STATE["building"], "done": _STATE["done"], "total": _STATE["total"],
                  "error": _STATE["error"], "loaded": bool(_STATE["payload"])}
    out = _decorate(cfg, payload)
    out.update(status)
    return out


def warm(cfg, tv, progress=lambda m, **k: None) -> None:
    """Called by the library refresh: brings the list up to date in that thread."""
    key = _key(cfg)
    with _LOCK:
        if _STATE["building"]:
            return
        _STATE.update(building=True, done=0, total=DAYS + 1, error=None)
    progress("Checking the last 3 months of new shows and seasons…")
    _run(cfg, tv, key, False)
