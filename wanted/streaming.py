"""My streaming services and "My shows" (titles watched outside the media server).

Works with any backend: Plex, Jellyfin, or none (streaming/cable only).
- Services: TMDB watch providers for one region (api.themoviedb.org, already on the allowlist).
  Only provider names are used; no logos are loaded.
- My shows: shows/movies added by search. Episode lists and air times come from TVmaze.
  People mark episodes watched by hand. Nothing is sent anywhere.
Show ids for My shows are negative (-my_titles.id) wherever they meet library show ids.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from datetime import date, datetime, timezone
from typing import Optional

from .db import db

CHANNEL_RE = re.compile(r"(?i)\b(amazon|apple tv|roku premium|prime video)\s+channels?\b|\bwith ads\b")
CABLE_ID = 0                        # "Cable / Antenna" in the services list
CABLE_NAME = "Cable / Antenna"
TYPES = ("flatrate", "free", "ads")  # included with a subscription, free, or free with ads

# Used when TMDB isn't set up (no network): the big US services and their TMDB provider ids.
FALLBACK_PROVIDERS = [
    (8, "Netflix"), (9, "Amazon Prime Video"), (337, "Disney Plus"), (15, "Hulu"), (1899, "Max"),
    (350, "Apple TV+"), (531, "Paramount Plus"), (386, "Peacock"), (73, "Tubi TV"), (300, "Pluto TV"),
    (43, "Starz"), (37, "Showtime"), (526, "AMC+"), (283, "Crunchyroll"), (2077, "Hallmark+"),
]


def my_id(show_id) -> Optional[int]:
    """-5 -> 5 (a My shows id); library ids -> None."""
    try:
        v = int(show_id)
    except (TypeError, ValueError):
        return None
    return -v if v < 0 else None


def region(cfg) -> str:
    return (getattr(cfg, "streaming_region", "") or getattr(cfg, "tmdb_country", "") or "US").upper()[:2]


def enabled(cfg) -> bool:
    return bool(getattr(cfg, "streaming_services", None)) or bool(getattr(cfg, "streaming_cable", False))


# ---------------------------------------------------------------------------
# provider catalog and per-title availability
# ---------------------------------------------------------------------------
def catalog(cfg, api=None) -> list:
    """[{id, name}] for Settings, most popular first. Cached 30 days; static list without TMDB."""
    from . import tmdb as T
    rows = []
    if T.configured(cfg):
        api = api or T.TMDB(cfg)
        reg = region(cfg)
        seen = {}
        for kind in ("tv", "movie"):
            try:
                data = api.get(f"/watch/providers/{kind}", {"watch_region": reg}, f"providers-{kind}-{reg}", 720) or {}
            except Exception:
                data = {}
            for p in data.get("results") or []:
                pid = int(p.get("provider_id") or 0)
                if not pid or CHANNEL_RE.search(str(p.get("provider_name") or "")):
                    continue                     # "X Amazon Channel" etc. are add-ons, not separate services
                pri = (p.get("display_priorities") or {}).get(reg, p.get("display_priority", 999))
                if pid not in seen or pri < seen[pid][1]:
                    seen[pid] = (str(p.get("provider_name") or "")[:60], pri if isinstance(pri, int) else 999)
        rows = [{"id": k, "name": v[0]} for k, v in sorted(seen.items(), key=lambda x: (x[1][1], x[1][0]))[:40] if v[0]]
    if not rows:
        rows = [{"id": i, "name": n} for i, n in FALLBACK_PROVIDERS]
    have = {r["id"] for r in rows}
    for pid in getattr(cfg, "streaming_services", []) or []:
        if pid not in have:
            rows.append({"id": pid, "name": dict(FALLBACK_PROVIDERS).get(pid, f"Service {pid}")})
    return rows


def providers(cfg, api, kind: str, tmdb_id: int, cached_only: bool = False) -> list:
    """[{id, name}] where a title streams in the region (subscription, free, or ads). Cached a week."""
    kind = "tv" if kind in ("tv", "show") else "movie"
    if not tmdb_id or api is None:
        return []
    name = f"wp-{kind}-{int(tmdb_id)}"
    try:
        data = api.peek(name, 168) if cached_only else api.get(f"/{kind}/{int(tmdb_id)}/watch/providers", None, name, 168)
    except Exception:
        data = None
    res = ((data or {}).get("results") or {}).get(region(cfg)) or {}
    out, seen = [], set()
    for t in TYPES:
        for p in res.get(t) or []:
            pid = int(p.get("provider_id") or 0)
            if pid and pid not in seen:
                seen.add(pid)
                out.append({"id": pid, "name": str(p.get("provider_name") or "")[:60]})
    return out


def mine(cfg, provs: list) -> list:
    """The providers in provs that are ticked in Settings, as names."""
    ticked = set(getattr(cfg, "streaming_services", []) or [])
    return [p["name"] for p in provs if p["id"] in ticked]


def on_label(names: list) -> str:
    if not names:
        return ""
    return "On " + names[0] + (f" +{len(names) - 1}" if len(names) > 1 else "")


def discover(cfg, api, kind: str, genre_ids=None, pages: int = 1) -> list:
    """Popular titles on the ticked services (TMDB discover). Cached a day."""
    ticked = [int(x) for x in getattr(cfg, "streaming_services", []) or []]
    if not ticked or api is None:
        return []
    kind = "tv" if kind in ("tv", "show") else "movie"
    params = {"watch_region": region(cfg), "with_watch_providers": "|".join(str(x) for x in sorted(ticked)),
              "with_watch_monetization_types": "flatrate|free|ads", "sort_by": "popularity.desc",
              "include_adult": "false", "vote_count.gte": "50"}
    if genre_ids:
        params["with_genres"] = "|".join(str(int(g)) for g in sorted(genre_ids))
    out = []
    for page in range(1, pages + 1):
        params["page"] = str(page)
        key = "disc-" + re.sub(r"[^a-z0-9]+", "-", f"{kind}-{params['with_watch_providers']}-{params.get('with_genres', '')}-{region(cfg)}-{page}")
        try:
            data = api.get(f"/discover/{kind}", dict(params), key, 24) or {}
        except Exception:
            data = {}
        out += data.get("results") or []
    return out


def remember(conn, kind: str, it: dict) -> None:
    """Keep title/poster path so the existing local poster proxy can serve the image."""
    kind = "tv" if kind in ("tv", "show") else "movie"
    d = it.get("first_air_date") or it.get("release_date") or ""
    conn.execute("INSERT OR REPLACE INTO tmdb_meta (kind, tmdb_id, title, year, poster_path, release_date, genre_ids)"
                 " VALUES (?,?,?,?,?,?,?)",
                 (kind, int(it["id"]), it.get("name") or it.get("title") or "", int(d[:4]) if d[:4].isdigit() else None,
                  it.get("poster_path") or "", d, json.dumps(it.get("genre_ids") or [g.get("id") for g in it.get("genres") or []])))


# ---------------------------------------------------------------------------
# My shows
# ---------------------------------------------------------------------------
def _tmdb_hits(api, q: str) -> list:
    from . import tmdb as T
    # The cache key carries a digest of the whole query, so different titles (e.g. in
    # Japanese, which the readable part drops) never share an answer.
    key = ("search-" + re.sub(r"[^a-z0-9]+", "-", q.lower())[:40] + "-"
           + hashlib.sha256(q.encode("utf-8")).hexdigest()[:16])
    try:
        data = api.get("/search/multi", {"query": q, "include_adult": "false"}, key, 24) or {}
    except T.TMDBAuthError:
        data = {}
    except Exception:
        data = {}
    return [r for r in (data.get("results") or [])[:16] if r.get("media_type") in ("tv", "movie") and r.get("id")]


def _tmdb_for_tvmaze(api, row: dict) -> Optional[dict]:
    """The TMDB show for a TVmaze search hit, by its TheTVDB or IMDb id (exact lookups only)."""
    for path, src, val in (("/find/{}", "tvdb_id", row.get("tvdb")), ("/find/{}", "imdb_id", row.get("imdb"))):
        val = str(val or "").strip()
        if not val or not re.fullmatch(r"(tt)?\d+", val):
            continue
        try:
            data = api.get(path.format(val), {"external_source": src}, f"find{src}-{val}", 720) or {}
        except Exception:
            data = {}
        tvr = [r for r in (data.get("tv_results") or []) if r.get("id")]
        if tvr:
            return dict(tvr[0], media_type="tv")
    return None


def search(cfg, tv, api, q: str) -> list:
    """Shows and movies to add. TMDB (shows and movies) when a key is set, plus TVmaze (shows),
    so streaming-only shows turn up too. Forgiving of one wrong word in the title."""
    from . import tmdb as T
    from .util import relaxed_queries, title_score
    q = (q or "").strip()[:80]
    if len(q) < 2:
        return []
    out = []
    hits = []
    if T.configured(cfg):
        api = api or T.TMDB(cfg)
        hits = _tmdb_hits(api, q)
        if not any(title_score(q, r.get("name") or r.get("title") or "") >= 0.75 for r in hits):
            seen = {(r["media_type"], r["id"]) for r in hits}
            for q2 in relaxed_queries(q, limit=3):
                for r in _tmdb_hits(api, q2):
                    if (r["media_type"], r["id"]) not in seen:
                        seen.add((r["media_type"], r["id"]))
                        hits.append(r)
                if any(title_score(q, r.get("name") or r.get("title") or "") >= 0.6 for r in hits):
                    break
    # TVmaze too: it lists web-only (streaming) shows and copes with small typos.
    maze = []
    if tv is not None:
        try:
            maze = tv.search_loose(q)
        except Exception:
            maze = []
    tmdb_tv = {r["id"] for r in hits if r["media_type"] == "tv"}
    extra_tvmaze = []
    for m in maze[:6]:
        if title_score(q, m.get("name") or "") < 0.5:
            continue
        found = _tmdb_for_tvmaze(api, m) if api is not None and T.configured(cfg) else None
        if not found:
            # Same title and year as a TMDB hit: it's the same show, keep the TMDB one.
            key = (re.sub(r"[^a-z0-9]+", "", (m.get("name") or "").lower()), str(m.get("year") or ""))
            found = next((r for r in hits if r["media_type"] == "tv" and key == (
                re.sub(r"[^a-z0-9]+", "", (r.get("name") or "").lower()), (r.get("first_air_date") or "")[:4])), None)
        if found:
            if found["id"] not in tmdb_tv:
                tmdb_tv.add(found["id"])
                hits.append(found)
        else:
            extra_tvmaze.append(m)
    if hits:
        with db() as conn:
            for r in hits:
                remember(conn, r["media_type"], r)
    for r in hits:
        mt = r.get("media_type")
        d = r.get("first_air_date") or r.get("release_date") or ""
        out.append({"kind": "show" if mt == "tv" else "movie", "tmdb_id": int(r["id"]), "tvmaze_id": None,
                    "title": r.get("name") or r.get("title") or "", "year": int(d[:4]) if d[:4].isdigit() else None,
                    "overview": (r.get("overview") or "")[:200],
                    "poster": f"/api/foryou/poster/{mt}/{int(r['id'])}" if r.get("poster_path") else ""})
    # Without a TMDB key every TVmaze hit is listed; with one, only hits TMDB doesn't know.
    for r in (maze if not T.configured(cfg) else extra_tvmaze):
        out.append({"kind": "show", "tmdb_id": None, "tvmaze_id": r.get("tvmaze_id"), "title": r.get("name") or "",
                    "year": int(r["year"]) if str(r.get("year") or "").isdigit() else None,
                    "overview": r.get("network") or "", "poster": ""})
    out.sort(key=lambda r: -title_score(q, r["title"]))
    out = out[:16]
    with db() as conn:
        have = {(r["kind"], r["tmdb_id"]) for r in conn.execute("SELECT kind, tmdb_id FROM my_titles WHERE tmdb_id IS NOT NULL")}
        have |= {(r["kind"], "m", r["tvmaze_id"]) for r in conn.execute("SELECT kind, tvmaze_id FROM my_titles WHERE tvmaze_id IS NOT NULL")}
    for r in out:
        r["added"] = (r["kind"], r["tmdb_id"]) in have or (r["kind"], "m", r["tvmaze_id"]) in have
    return out


def _tvmaze_for_tmdb(cfg, tv, api, tmdb_id: int) -> Optional[int]:
    try:
        ext = api.tv_external_ids(int(tmdb_id)) or {}
    except Exception:
        ext = {}
    if tv is None or not (ext.get("imdb_id") or ext.get("tvdb_id")):
        return None
    try:
        hit = tv.lookup(ext.get("imdb_id"), ext.get("tvdb_id"))
    except Exception:
        hit = None
    return int(hit["id"]) if hit and hit.get("id") else None


def add_title(cfg, tv, api, kind: str, user_id: int, tmdb_id=None, tvmaze_id=None) -> int:
    from . import tmdb as T
    kind = "movie" if kind == "movie" else "show"
    tmdb_id = int(tmdb_id) if str(tmdb_id or "").isdigit() else None
    tvmaze_id = int(tvmaze_id) if str(tvmaze_id or "").isdigit() else None
    if not tmdb_id and not tvmaze_id:
        raise ValueError("Pick a title from the search results.")
    if kind == "movie" and not tmdb_id:
        raise ValueError("Movies need a TMDB key (Settings → Recommendations).")
    title, year, poster, genres, runtime, network = "", None, "", [], None, ""
    if tmdb_id and T.configured(cfg):
        api = api or T.TMDB(cfg)
        tk = "tv" if kind == "show" else "movie"
        d = api.get(f"/{tk}/{tmdb_id}", None, f"{tk}-detail-{tmdb_id}", 168) or {}
        title = d.get("name") or d.get("title") or ""
        ds = d.get("first_air_date") or d.get("release_date") or ""
        year = int(ds[:4]) if ds[:4].isdigit() else None
        poster = d.get("poster_path") or ""
        genres = [g.get("name") for g in d.get("genres") or [] if g.get("name")]
        runtime = d.get("runtime") or ((d.get("episode_run_time") or [None])[0])
        network = ", ".join(n.get("name") for n in (d.get("networks") or [])[:1] if n.get("name"))
        if d.get("id"):
            with db() as conn:
                remember(conn, tk, d)
        if kind == "show" and not tvmaze_id:
            tvmaze_id = _tvmaze_for_tmdb(cfg, tv, api, tmdb_id)
    if kind == "show" and tvmaze_id and tv is not None:
        s = tv.show(tvmaze_id) or {}
        title = title or s.get("name") or ""
        if not year and (s.get("premiered") or "")[:4].isdigit():
            year = int(s["premiered"][:4])
        genres = genres or list(s.get("genres") or [])
        runtime = runtime or s.get("averageRuntime") or s.get("runtime")
        ch = s.get("network") or s.get("webChannel") or {}
        network = ch.get("name") or network
    if not title:
        raise ValueError("Couldn’t look that title up. Try again in a minute.")
    with db() as conn:
        row = None
        if tmdb_id:
            row = conn.execute("SELECT id FROM my_titles WHERE kind = ? AND tmdb_id = ?", (kind, tmdb_id)).fetchone()
        if not row and tvmaze_id:
            row = conn.execute("SELECT id FROM my_titles WHERE kind = ? AND tvmaze_id = ?", (kind, tvmaze_id)).fetchone()
        if row:
            mid = row["id"]
            has_eps = conn.execute("SELECT 1 FROM my_episodes WHERE my_id = ? LIMIT 1", (mid,)).fetchone()
        if row and (has_eps or kind != "show" or not tvmaze_id or tv is None):
            return row["id"]
        if row:
            # Added before while TVmaze was down: try loading its episodes again now, and keep the
            # TVmaze ID found this time so later refreshes include the title.
            other = conn.execute("SELECT id FROM my_titles WHERE kind = ? AND tvmaze_id = ? AND id != ?",
                                 (kind, tvmaze_id, mid)).fetchone()
            if other:
                # The same show is already listed under its TVmaze ID (added another way): use that
                # entry rather than giving two entries the same ID.
                mid = other["id"]
                if conn.execute("SELECT 1 FROM my_episodes WHERE my_id = ? LIMIT 1", (mid,)).fetchone():
                    return mid
            else:
                conn.execute("UPDATE my_titles SET tvmaze_id = ? WHERE id = ? AND tvmaze_id IS NULL", (tvmaze_id, mid))
            conn.commit()
            store_episodes(tv, mid, tvmaze_id)
            return mid
        mid = conn.execute(
            "INSERT INTO my_titles (kind, tmdb_id, tvmaze_id, title, year, poster_path, genres, runtime, network, added_by, added_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (kind, tmdb_id, tvmaze_id, title[:200], year, poster, json.dumps(genres[:6]), int(runtime) if runtime else None,
             network[:60], int(user_id), int(time.time()))).lastrowid
    if kind == "show" and tvmaze_id and tv is not None:
        store_episodes(tv, mid, tvmaze_id)
    return mid


def _stamp(ep) -> Optional[int]:
    s = ep.get("airstamp") or ""
    try:
        return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()) if s else None
    except ValueError:
        return None


def store_episodes(tv, mid: int, tvmaze_id: int) -> int:
    eps = tv.episodes(int(tvmaze_id)) or []
    rows = [(mid, int(e["season"]), int(e["number"]), (e.get("name") or "")[:200], e.get("airdate") or "", _stamp(e),
             e.get("runtime")) for e in eps if e.get("season") and e.get("number")]
    with db() as conn:
        conn.executemany("INSERT OR REPLACE INTO my_episodes (my_id, season, episode, title, airdate, airstamp, minutes)"
                         " VALUES (?,?,?,?,?,?,?)", rows)
    return len(rows)


def refresh_my_shows(cfg, tv, progress=lambda m, **k: None) -> int:
    with db() as conn:
        rows = conn.execute("SELECT id, tvmaze_id FROM my_titles WHERE kind = 'show' AND tvmaze_id IS NOT NULL").fetchall()
    for i, r in enumerate(rows):
        progress(f"Updating My shows ({i + 1}/{len(rows)})…", i + 1, len(rows))
        try:
            store_episodes(tv, r["id"], r["tvmaze_id"])
        except Exception:
            pass
    return len(rows)


def remove_title(mid: int) -> None:
    with db() as conn:
        conn.execute("DELETE FROM my_titles WHERE id = ?", (int(mid),))
        conn.execute("DELETE FROM my_episodes WHERE my_id = ?", (int(mid),))
        conn.execute("DELETE FROM my_watched WHERE my_id = ?", (int(mid),))
        conn.execute("DELETE FROM plan_sessions WHERE kind = 'show' AND ref = ? AND start_ts > ?", (str(-int(mid)), int(time.time())))


def mark(user_ids: list, mid: int, season: int, episode: int, watched: bool = True, through: bool = False,
         now: Optional[float] = None, added_for: Optional[list] = None) -> int:
    """Mark one episode (or a movie: season 0, episode 0) watched/unwatched for these people.
    through=True also marks every earlier aired episode ("I’m up to here").
    added_for, when given, collects the people who didn't already have it marked, so an Undo
    takes back only what this call added."""
    now = int(time.time() if now is None else now)
    season, episode = int(season), int(episode)
    with db() as conn:
        if not conn.execute("SELECT 1 FROM my_titles WHERE id = ?", (int(mid),)).fetchone():
            raise ValueError("That title isn’t in My shows.")
        keys = [(season, episode)]
        if (season > 0 or episode > 0) and watched:
            # Only episodes that exist and have aired (the same rule My list uses).
            aired = {(e["season"], e["episode"]) for e in episode_map(conn, now).get(-int(mid), [])}
            if (season, episode) not in aired:
                raise ValueError("That episode hasn’t aired yet (or isn’t in this show).")
            if through:
                keys = sorted(k for k in aired if k <= (season, episode))
        elif (season > 0 or episode > 0) and through:
            # Unmarking always works on what's already marked, even if an airdate has since moved.
            keys = sorted({(r["season"], r["episode"]) for r in conn.execute(
                "SELECT season, episode FROM my_watched WHERE my_id = ?", (int(mid),))
                if (r["season"], r["episode"]) <= (season, episode)})
        n = 0
        for u in {int(x) for x in user_ids}:
            for s, e in keys:
                if watched:
                    got = conn.execute("INSERT OR IGNORE INTO my_watched (user_id, my_id, season, episode, at) VALUES (?,?,?,?,?)",
                                       (u, int(mid), s, e, now)).rowcount
                    n += got
                    if got and added_for is not None and (s, e) == (season, episode) and u not in added_for:
                        added_for.append(u)
                else:
                    n += conn.execute("DELETE FROM my_watched WHERE user_id = ? AND my_id = ? AND season = ? AND episode = ?",
                                      (u, int(mid), s, e)).rowcount
    return n


# ---------------------------------------------------------------------------
# hooks used by watchprog (episodes, progress, metadata for My shows)
# ---------------------------------------------------------------------------
def episode_map(conn, now: Optional[float] = None) -> dict:
    """{-my_id: [episode dicts]} with aired episodes only, in order (same shape as watchprog.show_episodes)."""
    now = time.time() if now is None else now
    today = date.fromtimestamp(now).isoformat()
    out = {}
    rt = {r["id"]: r["runtime"] for r in conn.execute("SELECT id, runtime FROM my_titles WHERE kind = 'show'")}
    for r in conn.execute("SELECT * FROM my_episodes ORDER BY my_id, season, episode"):
        aired = (r["airstamp"] and r["airstamp"] <= now) or (not r["airstamp"] and r["airdate"] and r["airdate"] <= today)
        if not aired or r["my_id"] not in rt:
            continue
        m = r["minutes"] or rt.get(r["my_id"]) or 30
        out.setdefault(-r["my_id"], []).append({"season": r["season"], "episode": r["episode"], "title": r["title"] or "",
                                                "minutes": int(m), "estimated": not r["minutes"], "view_count": 0,
                                                "last_viewed_at": 0})
    return out


def progress_rows(conn, members: list) -> dict:
    """{member: {-my_id: {(s, e): at}}} for episodes marked by hand."""
    out = {}
    if not members:
        return out
    for r in conn.execute(f"SELECT * FROM my_watched WHERE season > 0 AND user_id IN ({','.join('?' * len(members))})",
                          [int(m) for m in members]):
        out.setdefault(r["user_id"], {}).setdefault(-r["my_id"], {})[(r["season"], r["episode"])] = r["at"]
    return out


def show_meta(conn) -> dict:
    """{-my_id: row-like dict} matching the columns watchprog reads from shows."""
    out = {}
    for r in conn.execute("SELECT * FROM my_titles WHERE kind = 'show'"):
        out[-r["id"]] = {"id": -r["id"], "title": r["title"], "year": r["year"], "thumb": "", "tvmaze_id": r["tvmaze_id"],
                         "tvdb_id": None, "tmdb_id": r["tmdb_id"], "genres": r["genres"], "network": r["network"] or "",
                         "poster": f"/api/foryou/poster/tv/{r['tmdb_id']}" if r["tmdb_id"] and r["poster_path"] else ""}
    return out


def next_airing(conn, mid: int, now: Optional[float] = None) -> Optional[dict]:
    now = time.time() if now is None else now
    r = conn.execute("SELECT season, episode, title, airstamp FROM my_episodes WHERE my_id = ? AND airstamp > ? "
                     "ORDER BY airstamp LIMIT 1", (int(mid), int(now))).fetchone()
    return dict(r) if r else None


def airing_label(airstamp: int, network: str, tz, now: Optional[float] = None) -> str:
    """'New episode tonight at 8 PM on CBS'."""
    now = time.time() if now is None else now
    dt = datetime.fromtimestamp(int(airstamp), tz)
    today = datetime.fromtimestamp(now, tz).date()
    t = f"{dt.hour % 12 or 12}{':%02d' % dt.minute if dt.minute else ''} {'AM' if dt.hour < 12 else 'PM'}"
    if dt.date() == today:
        day = "tonight" if dt.hour >= 17 else "today"
    elif (dt.date() - today).days == 1:
        day = "tomorrow"
    elif (dt.date() - today).days < 7:
        day = dt.strftime("%A")
    else:
        day = f"{dt.strftime('%b')} {dt.day}"
    return f"New episode {day} at {t}" + (f" on {network}" if network else "")


def my_list(cfg, members: list, now: Optional[float] = None, api=None) -> list:
    """My shows for the people picked: progress, next episode, where to watch, next airing."""
    from . import planner as P
    from . import watchprog as WP
    now = time.time() if now is None else now
    tz = P.tzinfo(cfg)
    with db() as conn:
        titles = [dict(r) for r in conn.execute("SELECT * FROM my_titles ORDER BY title COLLATE NOCASE")]
        eps = episode_map(conn, now)
        prog = progress_rows(conn, members)
        mv = {(r["user_id"], r["my_id"]) for r in conn.execute("SELECT user_id, my_id FROM my_watched WHERE season = 0")}
        nxt_air = {t["id"]: next_airing(conn, t["id"], now) for t in titles if t["kind"] == "show"}
    out = []
    for t in titles:
        sid = -t["id"]
        tk = "tv" if t["kind"] == "show" else "movie"
        item = {"id": t["id"], "show_id": sid if t["kind"] == "show" else None, "kind": t["kind"], "title": t["title"],
                "year": t["year"], "tmdb_id": t["tmdb_id"], "tvmaze_id": t["tvmaze_id"], "network": t["network"] or "",
                "genres": WP.genres_of(t["genres"]), "runtime": t["runtime"],
                "poster": f"/api/foryou/poster/{tk}/{t['tmdb_id']}" if t["tmdb_id"] and t["poster_path"] else ""}
        if api is not None and t["tmdb_id"]:
            item["services"] = mine(cfg, providers(cfg, api, tk, t["tmdb_id"], cached_only=True))
        else:
            item["services"] = []
        if t["kind"] == "movie":
            item["watched"] = all((m, t["id"]) in mv for m in members) if members else False
        else:
            lst = eps.get(sid) or []
            # Next = the first aired episode someone picked hasn't marked (a skipped one stays next).
            seen = [set(prog.get(m, {}).get(sid, {})) for m in members]
            if not members:
                i = 0 if lst else None
            else:
                i = next((k for k, e in enumerate(lst)
                          if not all((e["season"], e["episode"]) in w for w in seen)), None)
            item["aired"] = len(lst)
            item["watched_count"] = min((len(prog.get(m, {}).get(sid, {})) for m in members), default=0)
            item["next"] = None if i is None else {"season": lst[i]["season"], "episode": lst[i]["episode"],
                                                   "title": lst[i]["title"], "label": WP.ep_label(lst[i]["season"], lst[i]["episode"])}
            na = nxt_air.get(t["id"])
            item["airing"] = airing_label(na["airstamp"], t["network"] or "", tz, now) if na else ""
            item["airing_ts"] = na["airstamp"] if na else None
        out.append(item)
    return out
