"""What's on: TVmaze country + streaming schedules, matched locally to the library."""
from __future__ import annotations

import urllib.parse
import urllib.request
import json
import threading
import time
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path
from typing import Optional

from .db import DATA_DIR, db, household_uid
from .util import UA, fmt_code, parse_date

IMG_DIR = DATA_DIR / "cache" / "tvmaze-images"
SCHEDULE_TTL_HOURS = 6
NEW_SERIES_DAYS = 30
ALLOWED_IMAGE_HOSTS = frozenset({"static.tvmaze.com"})


def _channel_name(show: dict) -> str:
    net = show.get("network") or {}
    web = show.get("webChannel") or {}
    if isinstance(net, dict) and net.get("name"):
        name = str(net.get("name") or "").strip()
        if name:
            return name
    if isinstance(web, dict) and web.get("name"):
        return str(web.get("name") or "").strip()
    return ""


def _is_web(show: dict) -> bool:
    web = show.get("webChannel") or {}
    return bool(isinstance(web, dict) and web.get("name"))


def _date_window(today: date) -> list:
    return [today + timedelta(days=i) for i in range(-7, 8)]


def _is_new_series(show: dict, episodes: list, today: date) -> bool:
    premiered = parse_date(show.get("premiered"))
    if premiered and 0 <= (today - premiered).days <= NEW_SERIES_DAYS:
        return True
    for e in episodes:
        try:
            if int(e.get("season") or 0) == 1 and int(e.get("number") or 0) == 1:
                return True
        except (TypeError, ValueError):
            continue
    return False


def _season_releases(episodes: list, is_web: bool) -> list:
    groups = defaultdict(list)
    for e in episodes:
        d = parse_date(e.get("airdate"))
        try:
            season = int(e["season"]) if e.get("season") is not None else None
        except (TypeError, ValueError):
            season = None
        if season is None or not d:
            continue
        groups[(season, d.isoformat())].append(e)
    out = []
    for (season, iso), group in groups.items():
        if len(group) >= 3 or (is_web and len(group) >= 2):
            out.append({"season": season, "airdate": iso, "count": len(group)})
    out.sort(key=lambda r: r["airdate"])
    return out


def _release_for(releases: list, iso: str):
    if not iso:
        return None
    for r in releases:
        if r["airdate"] == iso:
            return r
    return None


def _library_maps(conn):
    by_tvmaze, by_imdb, by_tvdb = {}, {}, {}
    tracked = {}
    hid = household_uid(conn)
    for r in conn.execute(
        """SELECT s.id, s.tvmaze_id, s.imdb_id, s.tvdb_id, s.in_plex, p.track
           FROM shows s LEFT JOIN picks p ON p.show_id = s.id AND p.user_id = ?""",
        (hid,),
    ):
        rec = {
            "id": r["id"],
            "in_plex": bool(r["in_plex"]),
            "track": bool(r["track"]) if r["track"] is not None else False,
        }
        if r["tvmaze_id"]:
            by_tvmaze[int(r["tvmaze_id"])] = rec
        if r["imdb_id"]:
            by_imdb[str(r["imdb_id"]).replace("imdb://", "").lower()] = rec
        if r["tvdb_id"]:
            by_tvdb[str(r["tvdb_id"]).replace("tvdb://", "").replace("thetvdb://", "")] = rec
        tracked[r["id"]] = rec["track"]
    return by_tvmaze, by_imdb, by_tvdb


def _match_local(show: dict, by_tvmaze, by_imdb, by_tvdb):
    tid = show.get("id")
    if tid and int(tid) in by_tvmaze:
        return by_tvmaze[int(tid)]
    ext = show.get("externals") or {}
    imdb = (ext.get("imdb") or "").replace("imdb://", "").lower()
    if imdb and imdb in by_imdb:
        return by_imdb[imdb]
    tvdb = ext.get("thetvdb") or ext.get("tvdb")
    if tvdb and str(tvdb) in by_tvdb:
        return by_tvdb[str(tvdb)]
    return None


def fetch_window(tv, country: str, today: Optional[date] = None, progress=lambda m, **k: None, force: bool = False):
    """Pull 7 days back and 7 days ahead of broadcast + web schedules. Dedupe by show.

    Returns (by_show, stats) where stats has ok/failed counts and error strings
    (no secrets). force=True bypasses the on-disk TVmaze day cache.
    """
    today = today or date.today()
    days = _date_window(today)
    by_show = {}
    total = len(days) * 2
    step = 0
    failed = 0
    errors = []
    for day in days:
        step += 1
        progress(f"Loading broadcast schedule {day.isoformat()} ({step}/{total})…", current=step, total=total)
        rows, err = tv.schedule(day, country=country, force=force)
        if err and not rows:
            failed += 1
            if err not in errors:
                errors.append(err)
        for rec in rows or []:
            _ingest(by_show, rec, source="broadcast")
        step += 1
        progress(f"Loading streaming schedule {day.isoformat()} ({step}/{total})…", current=step, total=total)
        rows, err = tv.schedule_web(day, country=country, force=force)
        if err and not rows:
            failed += 1
            if err not in errors:
                errors.append(err)
        for rec in rows or []:
            _ingest(by_show, rec, source="web")
    return by_show, {"attempts": total, "failed": failed, "errors": errors}


def _ingest(by_show: dict, rec: dict, source: str) -> None:
    if not isinstance(rec, dict):
        return
    show = rec.get("show")
    if not show and isinstance(rec.get("_embedded"), dict):
        show = rec.get("_embedded", {}).get("show")
    # web schedule sometimes is the episode with an embedded or nested show
    if not show and rec.get("name") and rec.get("id") and rec.get("externals"):
        # unlikely bare show
        show = rec
    if not isinstance(show, dict) or not show.get("id"):
        # Some /schedule/web rows are episodes with a ` _links` only? Standard is .show
        return
    tid = int(show["id"])
    bucket = by_show.setdefault(tid, {"show": show, "episodes": [], "sources": set()})
    # Prefer a richer show record if a later row has more fields
    if (show.get("image") and not (bucket["show"] or {}).get("image")) or (
        _channel_name(show) and not _channel_name(bucket["show"])
    ):
        bucket["show"] = show
    else:
        # Keep first but fill missing image/network
        cur = bucket["show"]
        if not cur.get("image") and show.get("image"):
            cur["image"] = show.get("image")
        if not _channel_name(cur) and _channel_name(show):
            if show.get("network"):
                cur["network"] = show.get("network")
            if show.get("webChannel"):
                cur["webChannel"] = show.get("webChannel")
    ep = {
        "season": rec.get("season"),
        "number": rec.get("number"),
        "name": rec.get("name") or "",
        "airdate": rec.get("airdate") or "",
        "airtime": rec.get("airtime") or "",
        "source": source,
    }
    key = (ep["season"], ep["number"], ep["airdate"])
    existing = {(e["season"], e["number"], e["airdate"]) for e in bucket["episodes"]}
    if key not in existing:
        bucket["episodes"].append(ep)
    bucket["sources"].add(source)


def build_whats_on(cfg, tv, progress=lambda m, **k: None, force: bool = False) -> dict:
    country = getattr(cfg, "schedule_country", "US") or "US"
    today = date.today()
    by_show, stats = fetch_window(tv, country, today, progress, force=force)
    with db() as conn:
        by_tvmaze, by_imdb, by_tvdb = _library_maps(conn)
    rows = []
    networks = set()
    types = set()
    for tid, bucket in by_show.items():
        show = bucket["show"]
        episodes = bucket["episodes"]
        episodes.sort(key=lambda e: (e.get("airdate") or "9999", e.get("season") or 0, e.get("number") or 0))
        web = _is_web(show) or ("web" in bucket["sources"] and not show.get("network"))
        channel = _channel_name(show)
        if channel:
            networks.add(channel)
        typ = (show.get("type") or "").strip() or "Unknown"
        types.add(typ)
        genres = [g for g in (show.get("genres") or []) if g]
        releases = _season_releases(episodes, is_web=web or "web" in bucket["sources"])
        aired, upcoming = [], []
        for e in episodes:
            d = parse_date(e.get("airdate"))
            if not d:
                continue
            if d <= today:
                aired.append(e)
            if d >= today:
                upcoming.append(e)
        latest = aired[-1] if aired else None
        nxt = upcoming[0] if upcoming else None
        latest_rel = _release_for(releases, latest["airdate"] if latest else "")
        next_rel = _release_for(releases, nxt["airdate"] if nxt else "")
        image = (show.get("image") or {}) if isinstance(show.get("image"), dict) else {}
        local = _match_local(show, by_tvmaze, by_imdb, by_tvdb)
        in_plex = bool(local and local["in_plex"])
        tracked = bool(local and local["track"])
        new_series = _is_new_series(show, episodes, today)
        premiered = show.get("premiered") or ""
        rows.append({
            "tvmaze_id": tid,
            "show_id": local["id"] if local else None,
            "title": show.get("name") or "Unknown",
            "network": channel,
            "is_streaming": bool(web or show.get("webChannel")),
            "genres": genres,
            "type": typ,
            "premiered": premiered,
            "weight": int(show.get("weight") or 0),
            "in_plex": in_plex,
            "tracked": tracked,
            "not_in_library": not in_plex,
            "new_series": new_series,
            "has_poster": bool(image.get("medium") or image.get("original")),
            "image_url": image.get("medium") or image.get("original") or "",
            "latest_code": fmt_code(latest["season"], latest["number"]) if latest and latest.get("season") is not None and latest.get("number") is not None and not latest_rel else "",
            "latest_airdate": latest["airdate"] if latest else "",
            "latest_name": latest["name"] if latest else "",
            "latest_release": f"Season {latest_rel['season']} released" if latest_rel else "",
            "next_code": fmt_code(nxt["season"], nxt["number"]) if nxt and nxt.get("season") is not None and nxt.get("number") is not None and not next_rel else "",
            "next_airdate": nxt["airdate"] if nxt else "",
            "next_name": nxt["name"] if nxt else "",
            "next_release": f"Season {next_rel['season']} released" if next_rel else "",
        })
    rows.sort(key=lambda r: (r.get("next_airdate") or "9999", r["title"].lower()))
    images_on = bool(getattr(cfg, "schedule_images", True))
    if not images_on:
        for r in rows:
            r["has_poster"] = False
            r["image_url"] = ""
    error = None
    warning = None
    if not rows and stats.get("failed"):
        from .logutil import log_warning
        log_warning("TVmaze schedules failed: %s of %s (%s)", stats.get("failed"), stats.get("attempts"),
                    "; ".join(stats.get("errors") or []))
        error = "Couldn’t reach TVmaze for this week’s schedule. Check this computer’s internet connection, then retry."
    elif stats.get("failed"):
        warning = "A few schedule days didn’t load from TVmaze, so some shows may be missing. Retry to fill them in."
    return {
        "country": country,
        "today": today.isoformat(),
        "window_start": (today + timedelta(days=-7)).isoformat(),
        "window_end": (today + timedelta(days=7)).isoformat(),
        "images": images_on,
        "networks": sorted(networks, key=lambda n: n.lower()),
        "types": sorted(types, key=lambda n: n.lower()),
        "shows": rows,
        "error": error,
        "warning": warning,
        "failed": stats.get("failed") or 0,
        "attempts": stats.get("attempts") or 0,
    }


def cache_tvmaze_image(tvmaze_id: int, image_url: str) -> Optional[Path]:
    """Download a TVmaze poster once and keep it on disk. Host is locked to static.tvmaze.com."""
    IMG_DIR.mkdir(parents=True, exist_ok=True)
    dest = IMG_DIR / f"{int(tvmaze_id)}.jpg"
    if dest.exists() and dest.stat().st_size > 0:
        return dest
    if not image_url:
        return dest if dest.exists() else None
    try:
        host = urllib.parse.urlparse(image_url).hostname or ""
    except Exception:
        return None
    if host not in ALLOWED_IMAGE_HOSTS:
        return None
    from .httputil import build_opener, fetch_bytes
    data = fetch_bytes(image_url, build_opener(), {"User-Agent": UA, "Accept": "image/*"}, timeout=20)
    if data is None:
        return dest if dest.exists() else None
    if not data or len(data) < 40:
        return None
    dest.write_bytes(data)
    return dest


_BUILD_LOCK = threading.Lock()
_BUILT = {"payload": None, "at": 0.0, "key": ""}
_IMAGE_URLS = {}


def _sources_path() -> Path:
    IMG_DIR.mkdir(parents=True, exist_ok=True)
    return IMG_DIR / "sources.json"


def _save_image_index(rows: list) -> None:
    urls = {str(r["tvmaze_id"]): r.get("image_url") or "" for r in rows if r.get("image_url")}
    _IMAGE_URLS.update({int(k): v for k, v in urls.items() if v})
    try:
        existing = {}
        path = _sources_path()
        if path.exists():
            existing = json.loads(path.read_text(encoding="utf-8")) or {}
        existing.update(urls)
        path.write_text(json.dumps(existing), encoding="utf-8")
    except Exception:
        pass


def image_url_for(tvmaze_id: int) -> str:
    tid = int(tvmaze_id)
    if tid in _IMAGE_URLS:
        return _IMAGE_URLS[tid]
    try:
        path = _sources_path()
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8")) or {}
            url = data.get(str(tid)) or ""
            if url:
                _IMAGE_URLS[tid] = url
            return url
    except Exception:
        return ""
    return ""


def cached_or_fetch_image(tvmaze_id: int) -> Optional[Path]:
    return cache_tvmaze_image(int(tvmaze_id), image_url_for(tvmaze_id))


def get_whats_on(cfg, tv, progress=lambda m, **k: None, force: bool = False) -> dict:
    country = getattr(cfg, "schedule_country", "US") or "US"
    key = f"{country}:{date.today().isoformat()}:{int(bool(getattr(cfg, 'schedule_images', True)))}"
    with _BUILD_LOCK:
        if (
            not force
            and _BUILT["payload"]
            and _BUILT["key"] == key
            and time.time() - _BUILT["at"] < 300
            and not _BUILT["payload"].get("error")
        ):
            return rematch_local(_BUILT["payload"])
        try:
            payload = build_whats_on(cfg, tv, progress=progress, force=force)
        except Exception as e:
            from .logutil import log_exception
            log_exception("TVmaze schedule build failed", e, cfg)
            return {
                "country": country,
                "today": date.today().isoformat(),
                "images": bool(getattr(cfg, "schedule_images", True)),
                "networks": [],
                "types": [],
                "shows": [],
                "error": "Couldn’t load this week’s TVmaze schedule. Try again in a minute.",
                "warning": None,
                "failed": 0,
                "attempts": 0,
            }
        _save_image_index(payload.get("shows") or [])
        for row in payload.get("shows") or []:
            row.pop("image_url", None)
        if not payload.get("error"):
            _BUILT.update(payload=payload, at=time.time(), key=key)
        else:
            from .logutil import log_warning
            log_warning("TVmaze schedule load returned no shows: %s", payload.get("error"))
        return payload


def rematch_local(payload: dict) -> dict:
    """Refresh In Plex / Tracked badges from the local DB without calling TVmaze."""
    with db() as conn:
        by_tvmaze, by_imdb, by_tvdb = _library_maps(conn)
        by_id = {rec["id"]: rec for rec in list(by_tvmaze.values()) + list(by_imdb.values()) + list(by_tvdb.values())}
    rows = payload.get("shows") or []
    for r in rows:
        tid = r.get("tvmaze_id")
        local = by_tvmaze.get(int(tid)) if tid else None
        if local is None and r.get("show_id"):
            # Matched by IMDb/TVDB id when the list was built: keep using that library row.
            local = by_id.get(r["show_id"])
        r["show_id"] = local["id"] if local else r.get("show_id")
        r["in_plex"] = bool(local and local["in_plex"])
        r["tracked"] = bool(local and local["track"])
        r["not_in_library"] = not r["in_plex"]
    return payload
