"""Read-only Jellyfin client (GET requests only).

Built against the Jellyfin OpenAPI spec (https://api.jellyfin.org). The API key
is sent in the X-Emby-Token header (and the equivalent MediaBrowser
Authorization header newer servers prefer); it is never logged or written
anywhere except config.ini.

Everything here returns the same shapes the Plex reader does, so the rest of
the app doesn't care which server you use. Jellyfin item ids (32 hex chars)
take the place of Plex rating keys; TMDB/TVDB/IMDb ids come from ProviderIds.
"""
from __future__ import annotations

import re
import time
import urllib.error
import urllib.parse
from datetime import datetime, timezone
from typing import Optional

from .httputil import build_opener, fetch_bytes, http_json
from .util import CLIENT_ID, UA

PAGE = 200


class JellyfinError(RuntimeError):
    pass


def _headers(key: str) -> dict:
    return {
        "X-Emby-Token": key,
        "Authorization": f'MediaBrowser Client="Wanted", Device="Wanted", DeviceId="{CLIENT_ID}", Version="1", Token="{key}"',
        "Accept": "application/json",
        "User-Agent": UA,
    }


def jf_get(cfg, path: str, params: Optional[dict] = None, timeout: int = 60, retries: int = 3):
    key = getattr(cfg, "jellyfin_api_key", "")
    if not key:
        raise JellyfinError("No Jellyfin API key yet. Add it under Settings.")
    url = cfg.jellyfin_url.rstrip("/") + path
    if params:
        url += ("&" if "?" in url else "?") + urllib.parse.urlencode({k: v for k, v in params.items() if v not in (None, "")})
    _status, data = http_json(url, build_opener(cfg), _headers(key), timeout=timeout, retries=retries, cfg=cfg)
    if _status == 404:
        return None
    return data


def epoch(iso) -> Optional[int]:
    """Jellyfin dates look like 2024-03-02T05:06:07.1234567Z (UTC)."""
    if not iso or not isinstance(iso, str):
        return None
    try:
        return int(datetime.strptime(iso[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp())
    except ValueError:
        return None


def day(iso) -> Optional[str]:
    return iso[:10] if isinstance(iso, str) and len(iso) >= 10 and iso[4] == "-" else None


def provider_ids(item: dict) -> dict:
    """ProviderIds {"Tmdb": "1399", "Tvdb": "121361", "Imdb": "tt0944947"} -> lower-case keys, blanks dropped."""
    out = {}
    for k, v in ((item or {}).get("ProviderIds") or {}).items():
        v = str(v or "").strip()
        if v:
            out[str(k).lower()] = v
    return out


def _thumb(item: dict) -> str:
    tags = (item or {}).get("ImageTags") or {}
    if tags.get("Primary") and item.get("Id"):
        return f"/Items/{item['Id']}/Images/Primary?maxHeight=450&quality=85&tag={urllib.parse.quote(str(tags['Primary']))}"
    return ""


def paginate(cfg, params: dict, delay: float = 0.05, strict: bool = False) -> list:
    """Every item, page by page. strict: raise JellyfinError if a page is missing, instead of
    returning a partial list that looks complete."""
    items, start, known_total = [], 0, 0
    while True:
        p = dict(params, StartIndex=start, Limit=PAGE)
        data = jf_get(cfg, "/Items", p)
        if strict and not (isinstance(data, dict) and isinstance(data.get("Items"), list)):
            raise JellyfinError("Jellyfin didn’t return the whole list.")
        data = data or {}
        batch = data.get("Items") or [] if isinstance(data, dict) else []
        total = data.get("TotalRecordCount") if isinstance(data, dict) else None
        if total is not None:
            known_total = int(total)   # remembered, so a later page that drops it still can't end early
        if strict and not batch and start < known_total:
            raise JellyfinError("Jellyfin didn’t return the whole list.")
        items.extend(batch)
        start += len(batch)
        if not batch or (total is not None and start >= int(total)):
            break
        time.sleep(delay)
    return items


def libraries(cfg) -> list:
    """[{"key", "title", "type": "show"|"movie"}] from /Library/VirtualFolders (falls back to /Library/MediaFolders)."""
    out = []
    data = jf_get(cfg, "/Library/VirtualFolders", timeout=20)
    if isinstance(data, list):
        for f in data:
            ct = (f.get("CollectionType") or "").lower()
            if ct in ("tvshows", "movies") and f.get("ItemId") and f.get("Name"):
                out.append({"key": f["ItemId"], "title": f["Name"], "type": "show" if ct == "tvshows" else "movie"})
        return out
    data = jf_get(cfg, "/Library/MediaFolders", timeout=20) or {}
    for f in (data.get("Items") or []) if isinstance(data, dict) else []:
        ct = (f.get("CollectionType") or "").lower()
        if ct in ("tvshows", "movies") and f.get("Id") and f.get("Name"):
            out.append({"key": f["Id"], "title": f["Name"], "type": "show" if ct == "tvshows" else "movie"})
    return out


def users(cfg, strict: bool = False) -> list:
    data = jf_get(cfg, "/Users", timeout=20)
    if strict and not isinstance(data, list):
        raise JellyfinError("Couldn’t read Jellyfin’s user list.")
    return [u for u in (data or []) if isinstance(u, dict) and u.get("Id")] if isinstance(data, list) else []


def account_num(user_id: str) -> int:
    """Stable positive number for a Jellyfin user id (people are linked by number, like Plex accounts)."""
    h = "".join(c for c in str(user_id or "").lower() if c in "0123456789abcdef")
    return int(h[:12], 16) if len(h) >= 12 else 0


def household_user(cfg, us: Optional[list] = None) -> str:
    """Whose played/unplayed state counts for the household: the configured user, else the first admin."""
    us = users(cfg) if us is None else us
    want = (getattr(cfg, "jellyfin_user", "") or "").strip().lower()
    if want:
        for u in us:
            if (u.get("Name") or "").lower() == want:
                return u["Id"]
    for u in us:
        if (u.get("Policy") or {}).get("IsAdministrator"):
            return u["Id"]
    return us[0]["Id"] if us else ""


def _select(cfg, libs: list, kind: str, configured: list) -> list:
    secs = [l for l in libs if l["type"] == kind]
    want = [n.lower() for n in configured or []]
    if want:
        picked = [l for l in secs if l["title"].lower() in want]
        if picked:
            return picked
    return secs


_TAG_RE = re.compile(r"\s*[\[{](?:tmdbid|tvdbid|imdbid|tmdb|tvdb|imdb)[-=][^\]}]*[\]}]", re.I)


def clean_name(item: dict) -> str:
    """Jellyfin shows the folder name when it hasn't fetched metadata ("Inception (2010) [tmdbid-27205]");
    drop the id tags and a trailing (year) so titles match the rest of the app."""
    name = _TAG_RE.sub("", str(item.get("Name") or "")).strip()
    y = item.get("ProductionYear")
    m = re.match(r"^(.*\S)\s*\((\d{4})\)$", name)
    if m and (not y or str(y) == m.group(2)):
        name = m.group(1)
    return name


def dump_libraries(cfg, progress=lambda m, **k: None):
    """Same return value as plex.dump_libraries: (shows, episodes, choice)."""
    from .plex import select_show_sections
    progress("Reading Jellyfin libraries…")
    libs = libraries(cfg)
    choice = select_show_sections([dict(l, type="show") for l in libs if l["type"] == "show"],
                                  getattr(cfg, "jellyfin_libraries", []))
    choice["warning"] = choice["warning"].replace("Plex", "Jellyfin")
    uid = household_user(cfg)
    shows, episodes = [], []
    used = choice["sections"]
    for i, d in enumerate(used, 1):
        progress(f"Reading shows from {d['title']} ({i}/{len(used)})…", current=i, total=len(used))
        series = paginate(cfg, {"ParentId": d["key"], "Recursive": "true", "IncludeItemTypes": "Series",
                                "Fields": "ProviderIds,DateCreated,Genres", "EnableUserData": "true", "UserId": uid,
                                "EnableImageTypes": "Primary", "ImageTypeLimit": 1})
        progress(f"Reading episodes from {d['title']}…")
        eps = paginate(cfg, {"ParentId": d["key"], "Recursive": "true", "IncludeItemTypes": "Episode",
                             "Fields": "DateCreated", "ExcludeLocationTypes": "Virtual", "IsMissing": "false",
                             "EnableImageTypes": "", "EnableUserData": "true", "UserId": uid})
        leaf, last_add = {}, {}
        for e in eps:
            sid = str(e.get("SeriesId") or "")
            if not sid or e.get("IndexNumber") is None or e.get("ParentIndexNumber") is None:
                continue
            leaf[sid] = leaf.get(sid, 0) + 1
            added = epoch(e.get("DateCreated"))
            episodes.append({
                "grandparentRatingKey": sid,
                "title": e.get("Name"),
                "index": e.get("IndexNumber"),
                "parentIndex": e.get("ParentIndexNumber"),
                "originallyAvailableAt": day(e.get("PremiereDate")),
                "addedAt": added,
                "duration": ticks_to_s(e.get("RunTimeTicks")),
                "viewCount": int((e.get("UserData") or {}).get("PlayCount") or (1 if (e.get("UserData") or {}).get("Played") else 0)),
                "lastViewedAt": epoch((e.get("UserData") or {}).get("LastPlayedDate")),
            })
        for m in series:
            ext = provider_ids(m)
            ud = m.get("UserData") or {}
            n = leaf.get(str(m.get("Id")), 0)
            try:
                unplayed = int(ud.get("UnplayedItemCount")) if ud.get("UnplayedItemCount") is not None else None
            except (TypeError, ValueError):
                unplayed = None
            shows.append({
                "ratingKey": str(m.get("Id") or ""),
                "title": clean_name(m) or "Unknown",
                "year": m.get("ProductionYear"),
                "library": d["title"],
                "addedAt": epoch(m.get("DateCreated")),
                "leafCount": n,
                "viewedLeafCount": max(0, n - unplayed) if unplayed is not None else None,
                "lastViewedAt": epoch(ud.get("LastPlayedDate")),
                "thumb": _thumb(m),
                "imdb": ext.get("imdb"),
                "tvdb": ext.get("tvdb"),
                "tmdb": ext.get("tmdb"),
                "genres": [str(g) for g in (m.get("Genres") or [])][:6],
            })
    return shows, episodes, choice


def read_movies(cfg, progress=lambda m, **k: None) -> list:
    """Same rows as movies.read_plex_movies."""
    libs = libraries(cfg)
    secs = _select(cfg, libs, "movie", getattr(cfg, "jellyfin_movie_libraries", []))
    uid = household_user(cfg)
    out = []
    for i, d in enumerate(secs, 1):
        progress(f"Reading movies from {d['title']} ({i}/{len(secs)})…")
        for m in paginate(cfg, {"ParentId": d["key"], "Recursive": "true", "IncludeItemTypes": "Movie",
                                "Fields": "ProviderIds,DateCreated,Genres", "EnableUserData": "true", "UserId": uid,
                                "ExcludeLocationTypes": "Virtual", "EnableImageTypes": "Primary", "ImageTypeLimit": 1}):
            ext = provider_ids(m)
            ud = m.get("UserData") or {}
            try:
                tid = int(ext["tmdb"]) if ext.get("tmdb") else None
            except ValueError:
                tid = None
            out.append({
                "rating_key": str(m.get("Id") or ""),
                "title": clean_name(m),
                "year": m.get("ProductionYear"),
                "tmdb_id": tid,
                "imdb_id": ext.get("imdb"),
                "library": d["title"],
                "added_at": epoch(m.get("DateCreated")),
                "thumb": _thumb(m),
                "view_count": ud.get("PlayCount") or (1 if ud.get("Played") else 0),
                "last_viewed_at": epoch(ud.get("LastPlayedDate")),
                "content_rating": m.get("OfficialRating") or "",
                "duration": ticks_to_s(m.get("RunTimeTicks")),
                "genres": [str(g) for g in (m.get("Genres") or [])][:6],
            })
    return out


def ticks_to_s(v):
    """Jellyfin RunTimeTicks are 100-nanosecond units."""
    try:
        n = int(v)
    except (TypeError, ValueError):
        return None
    return n // 10_000_000 if n > 0 else None


def poster_bytes(cfg, thumb: str) -> Optional[bytes]:
    if not thumb or not thumb.startswith("/Items/") or not getattr(cfg, "jellyfin_api_key", ""):
        return None
    return fetch_bytes(cfg.jellyfin_url.rstrip("/") + thumb, build_opener(cfg),
                       {k: v for k, v in _headers(cfg.jellyfin_api_key).items() if k != "Accept"}, timeout=60)


def list_accounts(cfg) -> list:
    out = []
    for u in users(cfg):
        n = account_num(u["Id"])
        if n > 0 and u.get("Name"):
            out.append({"id": n, "name": str(u["Name"])})
    return out


def history_rows(items) -> list:
    """Played items -> one row per show (episodes) or movie, newest kept (same as plex.history_rows)."""
    best = {}
    for it in items or []:
        ud = it.get("UserData") or {}
        ts = epoch(ud.get("LastPlayedDate")) or 0
        if not ts:
            continue
        if it.get("Type") == "Episode":
            rk, kind, title = str(it.get("SeriesId") or ""), "show", clean_name({"Name": it.get("SeriesName")})
        elif it.get("Type") == "Movie":
            rk, kind, title = str(it.get("Id") or ""), "movie", clean_name(it)
        else:
            continue
        if not rk:
            continue
        k = (kind, rk)
        if k not in best or ts > best[k]["viewed_at"]:
            best[k] = {"kind": kind, "rating_key": rk, "title": title, "viewed_at": ts}
    return sorted(best.values(), key=lambda r: -r["viewed_at"])


def history_episodes(items) -> list:
    out = {}
    for it in items or []:
        if it.get("Type") != "Episode":
            continue
        ts = epoch((it.get("UserData") or {}).get("LastPlayedDate")) or 0
        rk = str(it.get("SeriesId") or "")
        si, ei = it.get("ParentIndexNumber"), it.get("IndexNumber")
        if not ts or not rk or si is None or ei is None:
            continue
        k = (rk, int(si), int(ei))
        if k not in out or ts > out[k]["viewed_at"]:
            out[k] = {"show_rk": rk, "season": int(si), "episode": int(ei), "viewed_at": ts,
                      "duration": ticks_to_s(it.get("RunTimeTicks"))}
    return list(out.values())


def watch_history_detail(cfg, account_id: int, limit: int = 1000) -> tuple:
    items = _played_items(cfg, account_id, limit)
    return history_rows(items), history_episodes(items)


def _played_items(cfg, account_id: int, limit: int) -> list:
    uid = next((u["Id"] for u in users(cfg) if account_num(u["Id"]) == int(account_id)), "")
    if not uid:
        return []
    params = {"Recursive": "true", "IsPlayed": "true", "IncludeItemTypes": "Movie,Episode",
              "SortBy": "DatePlayed", "SortOrder": "Descending", "Limit": int(limit),
              "Fields": "ProviderIds", "EnableUserData": "true", "EnableImageTypes": ""}
    data = jf_get(cfg, "/Items", dict(params, UserId=uid))
    if data is None:
        data = jf_get(cfg, f"/Users/{urllib.parse.quote(uid)}/Items", params)
    return (data or {}).get("Items") or [] if isinstance(data, dict) else []


def watch_history(cfg, account_id: int, limit: int = 400) -> list:
    """Recently played items for one Jellyfin user. GET /Items?UserId=…&IsPlayed=true
    (older servers: GET /Users/{id}/Items)."""
    uid = next((u["Id"] for u in users(cfg) if account_num(u["Id"]) == int(account_id)), "")
    if not uid:
        return []
    params = {"Recursive": "true", "IsPlayed": "true", "IncludeItemTypes": "Movie,Episode",
              "SortBy": "DatePlayed", "SortOrder": "Descending", "Limit": int(limit),
              "Fields": "ProviderIds", "EnableUserData": "true", "EnableImageTypes": ""}
    data = jf_get(cfg, "/Items", dict(params, UserId=uid))
    if data is None:
        data = jf_get(cfg, f"/Users/{urllib.parse.quote(uid)}/Items", params)
    return history_rows((data or {}).get("Items") or [] if isinstance(data, dict) else [])


def check(cfg, timeout: int = 10) -> dict:
    """GET /System/Info and the library list. {ok, detail | error, tv_libraries, movie_libraries}."""
    if not getattr(cfg, "jellyfin_url", ""):
        return {"ok": False, "error": "Enter the Jellyfin address, like http://192.168.1.10:8096"}
    if not getattr(cfg, "jellyfin_api_key", ""):
        return {"ok": False, "error": "Enter a Jellyfin API key (Dashboard → API Keys → +)."}
    t0 = time.perf_counter()
    try:
        info = jf_get(cfg, "/System/Info", timeout=timeout, retries=1)
        if not isinstance(info, dict):
            return {"ok": False, "error": "That address answered, but it doesn’t look like Jellyfin."}
        libs = libraries(cfg)
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            return {"ok": False, "error": "Jellyfin didn’t accept that API key."}
        return {"ok": False, "error": f"Jellyfin answered with an error ({e.code})."}
    except Exception:
        return {"ok": False, "error": "Couldn’t reach Jellyfin at that address. Check the IP and port (usually 8096)."}
    ver = info.get("Version") or ""
    return {
        "ok": True,
        "version": ver,
        "detail": "Connected to Jellyfin" + (f" v{ver}" if ver else "") + f" in {int((time.perf_counter() - t0) * 1000)} ms",
        "tv_libraries": [l["title"] for l in libs if l["type"] == "show"],
        "movie_libraries": [l["title"] for l in libs if l["type"] == "movie"],
    }
