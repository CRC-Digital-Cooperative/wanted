"""Refresh Plex inventory, TVmaze airing lists, and the wanted table."""
from __future__ import annotations

import json
import csv
import threading
import traceback
from datetime import date, datetime, timedelta, timezone
from io import StringIO

from . import qbit, showlink
from .db import DATA_DIR, POSTER_DIR, db, household_uid, meta_get, meta_set
from .mediaserver import dump_libraries, poster_bytes as plex_bytes
from .util import (
    clean_title,
    find_missing,
    movie_line,
    fmt_code,
    is_active_status,
    norm_title,
    APP_VERSION,
    now_local_str,
    official_from_tvmaze_eps,
    parse_date,
    range_codes,
)


class RefreshState:
    def __init__(self):
        self.lock = threading.Lock()
        self.running = False
        self.message = ""
        self.error = ""
        self.last_refresh = ""
        self.shows = 0
        self.tracked = 0
        self.wanted_shows = 0
        self.wanted_episodes = 0
        self.downloaded = 0
        self.progress_current = 0
        self.progress_total = 0
        self.library_warning = ""
        self.rev = 0  # goes up each time a refresh finishes, so pages know to reload

    def snapshot(self) -> dict:
        with self.lock:
            return {
                "running": self.running,
                "message": self.message,
                "error": self.error,
                "last_refresh": self.last_refresh,
                "shows": self.shows,
                "tracked": self.tracked,
                "wanted_shows": self.wanted_shows,
                "wanted_episodes": self.wanted_episodes,
                "downloaded": self.downloaded,
                "progress_current": self.progress_current,
                "progress_total": self.progress_total,
                "library_warning": self.library_warning,
                "rev": self.rev,
            }

    def set(self, **kwargs):
        with self.lock:
            for k, v in kwargs.items():
                setattr(self, k, v)


STATE = RefreshState()
REFRESH_LOCK = threading.Lock()
CFG = None
TV = None



def store_owned(conn, by_rk, episodes):
    conn.execute("DELETE FROM owned")
    for ep in episodes:
        sid = by_rk.get(ep["grandparentRatingKey"])
        if not sid:
            continue
        si, ei = ep.get("parentIndex"), ep.get("index")
        conn.execute(
            "INSERT INTO owned (show_id, season, episode, title, airdate, added_at, duration, view_count, last_viewed_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (sid, si, ei, ep.get("title"), ep.get("originallyAvailableAt"), ep.get("addedAt"),
             ep.get("duration"), ep.get("viewCount"), ep.get("lastViewedAt")),
        )


def owned_for_compute(conn, plex_rating_key=None, show_id=None):
    """Return owned episode dicts keyed by plex rating key (as find_missing expects a list)."""
    if show_id is not None:
        rows = conn.execute("SELECT * FROM owned WHERE show_id=?", (show_id,))
    else:
        rows = conn.execute("SELECT * FROM owned")
    # We need lists keyed by plex rating key for compute_wanted. Build both.
    return list(rows)


def upsert_shows(conn, plex_shows, episodes):
    latest = {}
    for ep in episodes:
        rk = ep["grandparentRatingKey"]
        ts = ep.get("addedAt")
        if ts is not None and (rk not in latest or int(ts) > int(latest[rk])):
            latest[rk] = int(ts)
    by_rk = {}
    for s in plex_shows:
        rk = s["ratingKey"]
        row = conn.execute("SELECT id FROM shows WHERE plex_rating_key = ?", (rk,)).fetchone()
        if not row:
            # Already added from TVmaze before it reached Plex? Take over that row.
            oid = showlink.find_orphan(conn, {"imdb_id": s.get("imdb"), "tvdb_id": s.get("tvdb"), "tmdb_id": s.get("tmdb")},
                                       s.get("title"), s.get("year"))
            if oid:
                conn.execute("UPDATE shows SET plex_rating_key=? WHERE id=?", (rk, oid))
                row = {"id": oid}
        last_ep = latest.get(rk)
        vals = (
            s["title"], s.get("year"), s.get("library"), 1,
            s.get("addedAt"), last_ep, s.get("thumb") or "", s.get("leafCount"),
            s.get("imdb"), s.get("tvdb"), s.get("tmdb"),
            datetime.now(timezone.utc).isoformat(),
        )
        if row:
            conn.execute(
                """UPDATE shows SET title=?, year=?, library=?, in_plex=?, added_at=?,
                   last_episode_added_at=?, thumb=?, leaf_count=?, imdb_id=?, tvdb_id=?, tmdb_id=?, updated_at=?
                   WHERE id=?""",
                vals + (row["id"],),
            )
            show_id = row["id"]
        else:
            cur = conn.execute(
                """INSERT INTO shows (title, year, library, in_plex, added_at, last_episode_added_at,
                   thumb, leaf_count, imdb_id, tvdb_id, tmdb_id, updated_at, plex_rating_key)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                vals + (rk,),
            )
            show_id = cur.lastrowid
        conn.execute("UPDATE shows SET viewed_leaf_count=?, last_viewed_at=?, genres=? WHERE id=?",
                     (s.get("viewedLeafCount"), s.get("lastViewedAt"), json.dumps(s.get("genres") or []), show_id))
        by_rk[rk] = show_id
    showlink.relink_orphans(conn)
    return by_rk


def default_and_apply_picks(conn, cfg, cutoff_ts: int, user_id=None):
    if user_id is None:
        user_id = household_uid(conn)
    rows = conn.execute("SELECT * FROM shows").fetchall()
    for s in rows:
        existing = conn.execute(
            "SELECT track FROM picks WHERE user_id = ? AND show_id = ?",
            (user_id, s["id"]),
        ).fetchone()
        if existing:
            continue
        last = max([x for x in (s["added_at"], s["last_episode_added_at"]) if x], default=0) or 0
        recent = last >= cutoff_ts
        if not s["in_plex"]:
            # Not-in-Plex rows are only tracked when the user adds them
            # (What's on / TVmaze search). Seeded ignore titles must never
            # become phantom library cards.
            continue
        track = 1 if (is_active_status(s["tvmaze_status"]) and recent) else 0
        conn.execute(
            "INSERT INTO picks (user_id, show_id, track, requested_by) VALUES (?, ?, ?, ?)",
            (user_id, s["id"], track, "Me"),
        )


def seed_statuses(conn, cfg, tv, recent_ids: set, progress):
    rows = list(conn.execute("SELECT * FROM shows"))
    tracked = {r["show_id"] for r in conn.execute("SELECT show_id FROM picks WHERE track = 1")}
    priority, rest = [], []
    for s in rows:
        if s["id"] in recent_ids or s["id"] in tracked or (s["in_plex"] == 0 and s["tvmaze_id"]):
            priority.append(s)
        else:
            rest.append(s)
    total = len(priority)
    for i, s in enumerate(priority, 1):
        progress(f"Looking up airing lists ({i}/{total})…", current=i, total=total)
        data = None
        if not s["tvmaze_id"]:
            data = tv.lookup(s["imdb_id"], s["tvdb_id"])
        elif not s["tvmaze_status"]:
            data = tv.show(int(s["tvmaze_id"]))
        if data and data.get("id"):
            conn.execute(
                "UPDATE shows SET tvmaze_id = ?, tvmaze_status = ? WHERE id = ?",
                (int(data["id"]), data.get("status") or s["tvmaze_status"], s["id"]),
            )
    for s in rest:
        if s["tvmaze_status"]:
            continue
        data, _fresh = (None, False)
        if s["imdb_id"]:
            data, _fresh = tv._read_cache(f"show-imdb-{s['imdb_id']}")
        if not data and s["tvdb_id"]:
            data, _fresh = tv._read_cache(f"show-thetvdb-{s['tvdb_id']}")
        if data and data.get("status"):
            conn.execute(
                "UPDATE shows SET tvmaze_id = COALESCE(?, tvmaze_id), tvmaze_status = ? WHERE id = ?",
                (data.get("id"), data.get("status"), s["id"]),
            )


def ignored(ignores, show, season, episode) -> bool:
    title_n = norm_title(show["title"])
    for ig in ignores:
        if int(ig["season"]) != int(season) or int(ig["episode"]) != int(episode):
            continue
        if ig["show_id"] and int(ig["show_id"]) == int(show["id"]):
            return True
        if ig["title"] and norm_title(ig["title"]) == title_n:
            return True
    return False


def _eps_checked(tv, tid):
    """(episodes, ok) from TVmaze; ok False means "couldn't tell", not "no episodes"."""
    if hasattr(tv, "episodes_checked"):
        return tv.episodes_checked(int(tid))
    return tv.episodes(int(tid)) or [], True


_HIT_RANK = {"done": 0, "downloading": 1, "stalled": 2}


def _best_hit(qbit_hits: dict, keys):
    """The most useful download for an episode: finished beats downloading beats stalled,
    then the exact episode beats its season pack beats a Complete pack."""
    found = []
    for i, k in enumerate(keys):
        h = qbit_hits.get(k)
        if h is None:
            continue
        if isinstance(h, str):            # older callers: a finished torrent's name
            h = {"kind": "done", "name": h, "progress": 1.0}
        found.append((_HIT_RANK.get(h.get("kind"), 3), i, h))
    return min(found, key=lambda t: (t[0], t[1]))[2] if found else None


def compute_wanted(conn, cfg, tv, qbit_hits, progress):
    """Rebuild Need to find. qbit_hits=None means "no new download info": each episode keeps
    the download status (and times) last seen for it."""
    today = date.today()
    try:
        window_start = date(today.year - cfg.years, today.month, today.day)
    except ValueError:
        window_start = date(today.year - cfg.years, today.month, 28)
    hid = household_uid(conn)
    tracked = list(conn.execute(
        """SELECT s.* FROM shows s
           JOIN picks p ON p.show_id = s.id
           WHERE p.user_id = ? AND p.track = 1""",
        (hid,),
    ))
    ignores = list(conn.execute("SELECT * FROM ignores"))
    prev = {(r["show_id"], r["season"], r["episode"]): dict(r) for r in conn.execute("SELECT * FROM wanted")}
    conn.execute("DELETE FROM wanted")
    first_ts = datetime.now(timezone.utc).timestamp()
    n_eps = 0
    # Plex rows first, so a show in two libraries is listed once.
    tracked.sort(key=lambda r: (0 if r["plex_rating_key"] else 1, r["id"]))
    done_tids = set()
    for i, s in enumerate(tracked, 1):
        progress(f"Comparing tracked shows ({i}/{len(tracked)})…", current=i, total=len(tracked))
        tid = s["tvmaze_id"]
        if tid and int(tid) in done_tids:
            continue
        if not tid:
            data = tv.lookup(s["imdb_id"], s["tvdb_id"])
            if data and data.get("id"):
                tid = int(data["id"])
                conn.execute(
                    "UPDATE shows SET tvmaze_id = ?, tvmaze_status = ? WHERE id = ?",
                    (tid, data.get("status"), s["id"]),
                )
        if not tid:
            continue
        done_tids.add(int(tid))
        eps, eps_ok = _eps_checked(tv, tid)
        if not eps_ok:
            # TVmaze couldn't be read: keep this show's list as it was rather than emptying it,
            # minus anything the library read just now says is owned.
            mine = [(k, row) for k, row in prev.items() if k[0] == s["id"] and not ignored(ignores, s, k[1], k[2])]
            owned = [{"parentIndex": r["season"], "index": r["episode"], "title": r["title"],
                      "originallyAvailableAt": r["airdate"]} for r in showlink.owned_rows_for(conn, s)]
            still = {(int(e["season"]), int(e["number"])) for e in find_missing(
                [{"season": k[1], "number": k[2], "name": row.get("name"), "airdate": row.get("airdate") or ""}
                 for k, row in mine], owned)}
            for k, row in mine:
                if (int(k[1]), int(k[2])) in still:
                    cols = list(row)
                    conn.execute(f"INSERT OR REPLACE INTO wanted ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                                 [row[c] for c in cols])
                    n_eps += 1
            continue
        official = official_from_tvmaze_eps(eps)
        window = []
        for e in official:
            d = parse_date(e.get("airdate"))
            if d and window_start <= d <= today:
                window.append(e)
        owned_rows = showlink.owned_rows_for(conn, s)
        owned = [{
            "parentIndex": r["season"],
            "index": r["episode"],
            "title": r["title"],
            "originallyAvailableAt": r["airdate"],
        } for r in owned_rows]
        missing = find_missing(window, owned)
        for e in missing:
            if ignored(ignores, s, e["season"], e["number"]):
                continue
            downloaded, tname, qstate, qprog = 0, None, "", 0.0
            q_times = (0, 0, 0)
            key = (s["id"], e["season"], e["number"])
            pack = (s["id"], e["season"], 0)
            allpack = (s["id"], -1, 0)
            hit = _best_hit(qbit_hits, (key, pack, allpack)) if qbit_hits is not None else None
            old = prev.get(key) if qbit_hits is None else None
            if old:
                downloaded, tname, qstate, qprog = (old["downloaded"] or 0, old["torrent_name"],
                                                    old["qstate"] or "", float(old["qprogress"] or 0))
                q_times = (int(old["q_added"] or 0), int(old["q_completed"] or 0), int(old["q_activity"] or 0))
            elif hit:
                tname = hit.get("name")
                q_times = (int(hit.get("added_on") or 0), int(hit.get("completion_on") or 0), int(hit.get("last_activity") or 0))
                if hit.get("kind") == "done":
                    downloaded, qprog = 1, 1.0
                elif hit.get("kind") in ("downloading", "stalled"):
                    qstate, qprog = hit["kind"], float(hit.get("progress") or 0)
            conn.execute(
                """INSERT OR REPLACE INTO wanted
                   (show_id, season, episode, name, airdate, downloaded, torrent_name, qstate, qprogress,
                    q_added, q_completed, q_activity)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (s["id"], e["season"], e["number"], e.get("name") or "", e.get("airdate") or "", downloaded, tname,
                 qstate, qprog) + q_times,
            )
            conn.execute(
                "INSERT OR IGNORE INTO wanted_first (show_id, season, episode, first_seen) VALUES (?, ?, ?, ?)",
                (s["id"], e["season"], e["number"], first_ts),
            )
            n_eps += 1
    return n_eps


def finale_map(episodes: list, seasons: list, status: str) -> dict:
    """season -> number of its last episode, only when TVmaze makes it clear.

    Uses the season's episodeOrder when TVmaze has it. Otherwise the last
    listed episode counts as the finale only once a later season exists or
    the show has ended (so a half-announced season isn't mislabeled).
    """
    listed = {}
    for e in episodes or []:
        sn, en = e.get("season"), e.get("number")
        if sn in (0, None) or en is None:
            continue
        listed[int(sn)] = max(listed.get(int(sn), 0), int(en))
    order = {}
    for se in seasons or []:
        if se.get("number") is not None and se.get("episodeOrder"):
            order[int(se["number"])] = int(se["episodeOrder"])
    top = max(list(listed) + [int(se["number"]) for se in seasons or [] if se.get("number") is not None] or [0])
    ended = (status or "").lower() in ("ended", "cancelled")
    out = {}
    for sn in set(listed) | set(order):
        if sn in order:
            out[sn] = order[sn]
        elif listed.get(sn) and (sn < top or ended):
            out[sn] = listed[sn]
    return out


def compute_extras(conn, tv, show_ids=None, today=None):
    """Season facts, upcoming episodes, and 'new season starts' for tracked shows."""
    today = today or date.today()
    horizon = today + timedelta(days=14)
    look_back = today - timedelta(days=8)     # for "Recently aired"
    hid = household_uid(conn)
    q = """SELECT s.* FROM shows s JOIN picks p ON p.show_id = s.id
           WHERE p.user_id = ? AND p.track = 1 AND s.tvmaze_id IS NOT NULL"""
    tracked = list(conn.execute(q, (hid,)))
    tables = ("upcoming", "show_seasons", "season_status")
    if show_ids is not None:
        wanted_ids = {int(x) for x in show_ids}
        tracked = [s for s in tracked if s["id"] in wanted_ids]
        stale = wanted_ids
    else:
        stale = set()
        for t in tables:
            stale |= {r[0] for r in conn.execute(f"SELECT DISTINCT show_id FROM {t}")}
    # Shows no longer tracked lose their rows now; tracked ones only once fresh data is in hand.
    keep = {s["id"] for s in tracked}
    for sid in stale - keep:
        for t in tables:
            conn.execute(f"DELETE FROM {t} WHERE show_id = ?", (sid,))
    ignores = list(conn.execute("SELECT * FROM ignores"))
    for s in tracked:
        tid = int(s["tvmaze_id"])
        eps, eps_ok = _eps_checked(tv, tid)
        if not eps_ok:
            continue  # TVmaze couldn't be read: keep what this show had
        for t in tables:
            conn.execute(f"DELETE FROM {t} WHERE show_id = ?", (s["id"],))
        seasons = tv.seasons(tid) or []
        fin = finale_map(eps, seasons, s["tvmaze_status"] or "")
        prem = {int(se["number"]): (se.get("premiereDate") or "") for se in seasons if se.get("number") is not None}
        for sn in set(fin) | set(prem):
            order = next((se.get("episodeOrder") for se in seasons if se.get("number") == sn), None)
            conn.execute(
                "INSERT OR REPLACE INTO show_seasons (show_id, season, episode_order, finale_ep, premiere_date) VALUES (?,?,?,?,?)",
                (s["id"], sn, order, fin.get(sn), prem.get(sn) or ""),
            )
        aired = [int(e["season"]) for e in eps if e.get("season") and parse_date(e.get("airdate")) and parse_date(e.get("airdate")) <= today]
        last_aired_season = max(aired) if aired else 0
        new_num, new_date = None, None
        for sn in sorted(prem):
            d = parse_date(prem[sn])
            if sn > last_aired_season and d and d > today:
                new_num, new_date = sn, prem[sn]
                break
        if new_num is None:
            # Season list may lag; an announced E01 counts too.
            for e in eps:
                d = parse_date(e.get("airdate"))
                if e.get("number") == 1 and e.get("season") and int(e["season"]) > last_aired_season and d and d > today:
                    new_num, new_date = int(e["season"]), e.get("airdate")
                    break
        conn.execute("UPDATE shows SET new_season_num = ?, new_season_date = ? WHERE id = ?", (new_num, new_date, s["id"]))
        try:
            owned_rows = showlink.owned_rows_for(conn, s)
            for row in season_stats(eps, fin, owned_rows, lambda sn, en: ignored(ignores, s, sn, en), today):
                conn.execute(
                    "INSERT OR REPLACE INTO season_status (show_id, season, aired, owned, finished, complete) VALUES (?,?,?,?,?,?)",
                    (s["id"], row["season"], row["aired"], row["owned"], int(row["finished"]), int(row["complete"])),
                )
        except Exception:
            traceback.print_exc()
        for e in eps:
            d = parse_date(e.get("airdate"))
            if not d or not (look_back <= d <= horizon) or e.get("season") in (0, None) or e.get("number") is None:
                continue
            conn.execute(
                "INSERT OR REPLACE INTO upcoming (show_id, season, episode, name, airdate, airtime, airstamp) VALUES (?,?,?,?,?,?,?)",
                (s["id"], int(e["season"]), int(e["number"]), e.get("name") or "", e.get("airdate") or "",
                 e.get("airtime") or "", e.get("airstamp") or ""),
            )


def season_stats(eps: list, fin: dict, owned_rows, is_ignored, today=None) -> list:
    """Per season: aired episodes, how many are in Plex (ignored ones count as handled),
    whether the season has finished airing, and whether it is complete in Plex."""
    today = today or date.today()
    official = official_from_tvmaze_eps(eps)
    by_season = {}
    for e in official:
        by_season.setdefault(e["season"], []).append(e)
    owned = [{"parentIndex": r["season"], "index": r["episode"], "title": r["title"],
              "originallyAvailableAt": r["airdate"]} for r in owned_rows]
    out = []
    for sn in sorted(by_season):
        lst = by_season[sn]
        aired = [e for e in lst if parse_date(e.get("airdate")) and parse_date(e["airdate"]) <= today]
        if not aired:
            continue
        missing = [e for e in find_missing(aired, owned) if not is_ignored(e["season"], e["number"])]
        future = [e for e in lst if not (parse_date(e.get("airdate")) and parse_date(e["airdate"]) <= today)]
        last = fin.get(sn)
        if last:
            finished = any(e["number"] >= last for e in aired)
        else:
            finished = not future and sn < max(by_season)
        n_owned = len(aired) - len(missing)
        out.append({"season": sn, "aired": len(aired), "owned": n_owned,
                    "finished": bool(finished), "complete": bool(finished and not missing)})
    return out


def _flags(fin: dict, season, episode) -> list:
    out = []
    if int(episode) == 1:
        out.append("premiere")
    f = fin.get(int(season))
    if f and int(episode) == int(f):
        out.append("finale")
    return out


def _finales(conn) -> dict:
    out = {}
    for r in conn.execute("SELECT show_id, season, finale_ep FROM show_seasons WHERE finale_ep IS NOT NULL"):
        out.setdefault(r["show_id"], {})[int(r["season"])] = int(r["finale_ep"])
    return out


def upcoming_payload(conn, days: int = 7, today=None) -> list:
    today = today or date.today()
    end = today + timedelta(days=days - 1)
    fins = _finales(conn)
    ignores = list(conn.execute("SELECT * FROM ignores"))
    wanted_map = _wanted_map(conn)
    out = []
    for r in conn.execute(
        """SELECT u.*, s.title, s.network, s.in_plex, s.tvmaze_id, s.tvdb_id, s.tmdb_id, s.tvmaze_status FROM upcoming u JOIN shows s ON s.id = u.show_id
           ORDER BY u.airdate, CASE WHEN COALESCE(u.airtime, '') = '' THEN '99:99' ELSE u.airtime END, s.title COLLATE NOCASE, u.season, u.episode"""
    ):
        d = parse_date(r["airdate"])
        if not d or d < today or d > end:
            continue
        out.append({
            "show_id": r["show_id"], "title": r["title"], "network": r["network"] or "", **_link_ids(r),
            "season": r["season"], "episode": r["episode"], "code": fmt_code(r["season"], r["episode"]),
            "name": r["name"] or "", "airdate": r["airdate"], "airtime": r["airtime"] or "",
            "airstamp": r["airstamp"] or "", "in_plex": bool(r["in_plex"]),
            "flags": _flags(fins.get(r["show_id"], {}), r["season"], r["episode"]),
            # Today's episodes may already be in Plex or downloaded.
            "status": _airing_status(conn, ignores, wanted_map, r) if d == today else "",
            "progress": _qprogress(wanted_map, r) if d == today else 0.0,
            "tvmaze_status": r["tvmaze_status"] or "",
            **(_qtimes(wanted_map, r) if d == today else {"q_since": 0, "q_completed": 0}),
        })
    return out


def _wanted_map(conn) -> dict:
    return {(w["show_id"], int(w["season"]), int(w["episode"])): (int(w["downloaded"] or 0), w["qstate"] or "", float(w["qprogress"] or 0),
                                                              stalled_since(w["q_activity"], w["q_added"]), int(w["q_completed"] or 0))
            for w in conn.execute("SELECT show_id, season, episode, downloaded, qstate, qprogress, q_added, q_activity, q_completed FROM wanted")}


def stalled_since(activity, added) -> int:
    """When a stalled torrent last did anything (last activity, else when it was added)."""
    a, b = int(activity or 0), int(added or 0)
    return a if a > 0 else b


def _qtimes(wanted_map, r) -> dict:
    v = wanted_map.get((r["show_id"], int(r["season"]), int(r["episode"])))
    return {"q_since": v[3], "q_completed": v[4]} if v else {"q_since": 0, "q_completed": 0}


def _qprogress(wanted_map, r) -> float:
    v = wanted_map.get((r["show_id"], int(r["season"]), int(r["episode"])))
    return round(v[2], 3) if v else 0.0


def _airing_status(conn, ignores, wanted_map, r) -> str:
    key = (r["show_id"], int(r["season"]), int(r["episode"]))
    if key in wanted_map:
        done, qstate = wanted_map[key][0], wanted_map[key][1]
        if done:
            return "downloaded"
        return qstate if qstate in ("downloading", "stalled") else "missing"
    show = {"id": r["show_id"], "title": r["title"]}
    if ignored(ignores, show, r["season"], r["episode"]):
        return "ignored"
    s = conn.execute("SELECT * FROM shows WHERE id=?", (r["show_id"],)).fetchone()
    owned = {(int(o["season"]), int(o["episode"])) for o in showlink.owned_rows_for(conn, s)
             if str(o["season"]).isdigit() and str(o["episode"]).isdigit()} if s else set()
    if (key[1], key[2]) in owned:
        return "in_plex"
    # Not owned by number and not missing: compute_wanted matched it by title + air date.
    return "in_plex" if s and s["in_plex"] else "missing"


def recent_payload(conn, days: int = 7, today=None) -> list:
    """Tracked shows' episodes that aired in the last `days` days (yesterday back), with Plex/qBit status."""
    today = today or date.today()
    start = today - timedelta(days=days)
    fins = _finales(conn)
    ignores = list(conn.execute("SELECT * FROM ignores"))
    wanted_map = _wanted_map(conn)
    hid = household_uid(conn)
    tracked = {r["show_id"] for r in conn.execute("SELECT show_id FROM picks WHERE user_id=? AND track=1", (hid,))}
    from . import rssfeed
    rss = rssfeed.lookup(conn)
    out = []
    for r in conn.execute(
        """SELECT u.*, s.title, s.network, s.in_plex, s.tvmaze_id, s.tvdb_id, s.tmdb_id, s.tvmaze_status FROM upcoming u JOIN shows s ON s.id = u.show_id
           ORDER BY u.airdate DESC, CASE WHEN COALESCE(u.airtime, '') = '' THEN '99:99' ELSE u.airtime END,
                    s.title COLLATE NOCASE, u.season, u.episode"""
    ):
        d = parse_date(r["airdate"])
        if not d or d < start or d >= today or r["show_id"] not in tracked:
            continue
        out.append({
            "show_id": r["show_id"], "title": r["title"], "network": r["network"] or "", **_link_ids(r),
            "season": r["season"], "episode": r["episode"], "code": fmt_code(r["season"], r["episode"]),
            "name": r["name"] or "", "airdate": r["airdate"], "airtime": r["airtime"] or "",
            "flags": _flags(fins.get(r["show_id"], {}), r["season"], r["episode"]),
            "status": _airing_status(conn, ignores, wanted_map, r),
            "rss": (rssfeed.hit_for(rss, r["show_id"], r["season"], r["episode"]) or {}).get("title", ""),
            "progress": _qprogress(wanted_map, r),
            "tvmaze_status": r["tvmaze_status"] or "",
            **_qtimes(wanted_map, r),
        })
    return out


_EXPORT_LOCK = threading.RLock()


def write_exports(conn, cfg):
    """Rewrite the export files. One at a time, reading the data inside the lock, so an older
    render can never finish last and replace newer output."""
    with _EXPORT_LOCK:
        return _write_exports(conn, cfg)


def _write_exports(conn, cfg):
    wanted_rows = wanted_payload(conn)
    lines = [
        "Wanted — missing aired episodes for tracked shows",
        f"Lookback: {cfg.years} years. Recently added window: {cfg.days} days.",
        f"Generated: {now_local_str()}",
        "",
    ]
    in_plex_missing, downloaded, in_qbit = [], [], []
    for s in wanted_rows:
        still = [e for e in s["missing"] if not e["downloaded"] and not e.get("qstate")]
        busy = [e for e in s["missing"] if not e["downloaded"] and e.get("qstate")]
        if busy:
            in_qbit.append((s, busy))
        got = [e for e in s["missing"] if e["downloaded"]]
        if still:
            in_plex_missing.append((s, still))
        if got:
            downloaded.append((s, got))
    if in_plex_missing:
        lines.append("=== Need to find ===")
        for s, still in in_plex_missing:
            lines.append(f"{clean_title(s['title'])}: {range_codes(still)}")
        lines.append("")
    if in_qbit:
        lines.append("=== In qBittorrent, not finished (DOWNLOADING / STALLED) ===")
        for s, busy in in_qbit:
            parts = [f"{e['code']} {'STALLED' if e['qstate'] == 'stalled' else 'DOWNLOADING %d%%' % int(e['qprogress'] * 100)}" for e in busy]
            lines.append(f"{clean_title(s['title'])}: {', '.join(parts)}")
        lines.append("")
    if downloaded:
        lines.append("=== Downloaded but not in Plex yet ===")
        for s, got in downloaded:
            lines.append(f"{clean_title(s['title'])}: {range_codes(got)}")
        lines.append("")
    try:
        from .movies import tracked_for_export
        mv = tracked_for_export(conn)
    except Exception:
        mv = []
    if mv:
        lines.append("=== Movies to find (tracked) ===")
        try:
            from .certs import labels
            ratings = labels(conn, [m["tmdb_id"] for m in mv], getattr(cfg, "tmdb_country", "US"))
        except Exception:
            ratings = {}
        for m in mv:
            r = ratings.get(m["tmdb_id"], "")
            lines.append(movie_line(m["title"], m["year"]) + (f" [{r}]" if r else ""))
        lines.append("")
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    (DATA_DIR / "wanted.txt").write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    buf = StringIO()
    w = csv.writer(buf)
    w.writerow(["show", "code", "season", "episode", "name", "airdate", "downloaded", "status"])
    for s in wanted_rows:
        for e in s["missing"]:
            status = ("downloaded_not_in_plex" if e["downloaded"] else
                      "stalled_in_qbittorrent" if e.get("qstate") == "stalled" else
                      "downloading_in_qbittorrent" if e.get("qstate") == "downloading" else "missing")
            w.writerow([clean_title(s["title"]), e["code"], e["season"], e["episode"], e["name"], e["airdate"], int(e["downloaded"]), status])
    (DATA_DIR / "wanted.csv").write_text(buf.getvalue(), encoding="utf-8")


def _num(v):
    """Only real numeric ids are used for info links (never guessed)."""
    v = str(v or "").strip()
    return int(v) if v.isdigit() and int(v) > 0 else None


def _link_ids(r) -> dict:
    return {"tvmaze_id": _num(r["tvmaze_id"]), "tvdb_id": _num(r["tvdb_id"]), "tmdb_id": _num(r["tmdb_id"])}


def wanted_payload(conn) -> list:
    shows = {}
    order = []
    q = """
        SELECT w.*, s.title, s.id AS sid, s.network, s.tvmaze_id, s.tvdb_id, s.tmdb_id, s.tvmaze_status, f.first_seen
        FROM wanted w JOIN shows s ON s.id = w.show_id
        LEFT JOIN wanted_first f ON f.show_id = w.show_id AND f.season = w.season AND f.episode = w.episode
        ORDER BY s.title COLLATE NOCASE, w.season, w.episode
    """
    fins = _finales(conn)
    from . import rssfeed
    rss = rssfeed.lookup(conn)
    for r in conn.execute(q):
        sid = r["sid"]
        if sid not in shows:
            shows[sid] = {"id": sid, "title": r["title"], "network": r["network"] or "", "missing": [],
                          "tvmaze_status": r["tvmaze_status"] or "", **_link_ids(r)}
            order.append(sid)
        shows[sid]["missing"].append({
            "season": r["season"],
            "episode": r["episode"],
            "code": fmt_code(r["season"], r["episode"]),
            "name": r["name"] or "",
            "airdate": r["airdate"] or "",
            "downloaded": bool(r["downloaded"]),
            "qstate": r["qstate"] or "",
            "qprogress": round(float(r["qprogress"] or 0), 3),
            "torrent": r["torrent_name"] or "",
            "q_added": int(r["q_added"] or 0), "q_activity": int(r["q_activity"] or 0),
            "q_completed": int(r["q_completed"] or 0),
            "q_since": stalled_since(r["q_activity"], r["q_added"]),
            "first_seen": float(r["first_seen"] or 0),
            "flags": _flags(fins.get(sid, {}), r["season"], r["episode"]),
            "rss": (rssfeed.hit_for(rss, sid, r["season"], r["episode"]) or {}).get("title", ""),
        })
    rows = [shows[i] for i in order]
    for s in rows:
        s["range"] = range_codes(s["missing"])
        s["downloaded_count"] = sum(1 for e in s["missing"] if e["downloaded"])
    rows.sort(key=lambda s: (0 if len(s["missing"]) < 5 else 1, len(s["missing"]), s["title"].lower()))
    return rows


def shows_payload(conn, user_id: int = 1) -> list:
    rows = []
    owned_map = {
        r["show_id"]: r["c"]
        for r in conn.execute(
            "SELECT show_id, COUNT(*) c FROM owned WHERE season NOT IN (0, '0') GROUP BY show_id"
        )
    }
    wanted_map = {
        r["show_id"]: r["c"]
        for r in conn.execute("SELECT show_id, COUNT(*) c FROM wanted GROUP BY show_id")
    }
    q = """
        SELECT s.*, p.track
        FROM shows s
        LEFT JOIN picks p ON p.show_id = s.id AND p.user_id = ?
        ORDER BY s.title COLLATE NOCASE
    """
    fins = _finales(conn)
    seasons = {}
    for x in conn.execute("SELECT * FROM season_status ORDER BY show_id, season"):
        seasons.setdefault(x["show_id"], []).append({
            "season": x["season"], "aired": x["aired"], "owned": x["owned"],
            "finished": bool(x["finished"]), "complete": bool(x["complete"])})
    for r in conn.execute(q, (user_id,)):
        # Library views: Plex shows, or shows the user added from TVmaze.
        # Ignore-list seed rows must never appear as "Not in Plex" cards.
        if not r["in_plex"] and not r["tvmaze_id"]:
            continue
        if not r["in_plex"] and r["track"] is None:
            continue
        poster = POSTER_DIR / f"{r['id']}.jpg"
        owned_n = owned_map.get(r["id"], 0)
        if "missing_count" in r.keys() and r["missing_count"] is not None:
            missing_n = int(r["missing_count"])
        else:
            missing_n = wanted_map.get(r["id"], 0)
        if not owned_n and r["leaf_count"]:
            owned_n = int(r["leaf_count"] or 0)
        next_code = ""
        next_flags = []
        if r["next_season"] is not None and r["next_episode"] is not None:
            next_code = fmt_code(r["next_season"], r["next_episode"])
            if r["track"]:
                next_flags = _flags(fins.get(r["id"], {}), r["next_season"], r["next_episode"])
        rows.append({
            "id": r["id"],
            "title": r["title"],
            "year": r["year"],
            "library": r["library"] or "",
            "tvmaze_status": r["tvmaze_status"] or "",
            "in_plex": bool(r["in_plex"]),
            "track": bool(r["track"]) if r["track"] is not None else False,
            "has_poster": poster.exists() or bool(r["thumb"]),
            "tvmaze_id": r["tvmaze_id"],
            "tvdb_id": _num(r["tvdb_id"]), "tmdb_id": _num(r["tmdb_id"]),
            "network": r["network"] if "network" in r.keys() else "",
            "next_code": next_code,
            "next_name": (r["next_name"] if "next_name" in r.keys() else "") or "",
            "next_airdate": (r["next_airdate"] if "next_airdate" in r.keys() else "") or "",
            "owned_count": owned_n,
            "missing_count": missing_n,
            "next_flags": next_flags,
            "new_season_num": r["new_season_num"] if (r["track"] and "new_season_num" in r.keys()) else None,
            "new_season_date": (r["new_season_date"] or "") if (r["track"] and "new_season_date" in r.keys()) else "",
            "leaf_count": int(r["leaf_count"] or 0),
            "watched_count": int(r["viewed_leaf_count"] or 0),
            "last_viewed_at": int(r["last_viewed_at"] or 0),
            "seasons": seasons.get(r["id"], []),
            "complete": show_complete(seasons.get(r["id"], []), r["tvmaze_status"] or ""),
        })
    return rows


def show_complete(seasons: list, status: str = "") -> bool:
    """Every aired season is in Plex: finished seasons complete, and a season still airing is caught up."""
    if not seasons:
        return False
    return all(x["complete"] or (not x["finished"] and x["owned"] >= x["aired"]) for x in seasons)


def stats_payload(conn, now=None) -> dict:
    """Quick numbers for the header."""
    now = now or datetime.now(timezone.utc).timestamp()
    week = int(now - 7 * 86400)
    day = int(now - 86400)
    row = conn.execute(
        """SELECT
             SUM(CASE WHEN downloaded=0 AND COALESCE(qstate,'')='' THEN 1 ELSE 0 END) missing,
             SUM(CASE WHEN downloaded=0 AND qstate='downloading' THEN 1 ELSE 0 END) downloading,
             SUM(CASE WHEN downloaded=0 AND qstate='stalled' THEN 1 ELSE 0 END) stalled,
             SUM(CASE WHEN downloaded=1 THEN 1 ELSE 0 END) downloaded,
             SUM(CASE WHEN downloaded=1 AND q_completed > 0 AND q_completed <= ? THEN 1 ELSE 0 END) not_in_plex
           FROM wanted""", (day,)).fetchone()
    added = conn.execute("SELECT COUNT(*) c FROM owned WHERE added_at >= ? AND season NOT IN (0, '0')", (week,)).fetchone()["c"]
    try:
        movies = conn.execute("SELECT COUNT(*) c FROM movies_owned WHERE added_at >= ?", (week,)).fetchone()["c"]
    except Exception:
        movies = 0
    return {k: int(row[k] or 0) for k in ("missing", "downloading", "stalled", "downloaded", "not_in_plex")} | {
        "added_week": int(added or 0), "movies_week": int(movies or 0)}


def bootstrap(user_id: int = 1, family_mode: bool = False) -> dict:
    with db() as conn:
        last = meta_get(conn, "last_refresh", "")
        if last and not STATE.last_refresh:
            STATE.set(last_refresh=last)
        warn = meta_get(conn, "library_warning", "") or ""
        if warn and not STATE.library_warning:
            STATE.set(library_warning=warn)
        st = STATE.snapshot()
        if warn and not st.get("library_warning"):
            st["library_warning"] = warn
        try:
            from . import health
            st["connections"] = health.cached()
        except Exception:
            pass
        hid = household_uid(conn)
        st["app_version"] = APP_VERSION
        st["shows"] = conn.execute("SELECT COUNT(*) c FROM shows").fetchone()["c"]
        st["tracked"] = conn.execute(
            "SELECT COUNT(*) c FROM picks WHERE user_id=? AND track=1", (hid,)
        ).fetchone()["c"]
        st["wanted_shows"] = conn.execute("SELECT COUNT(DISTINCT show_id) c FROM wanted").fetchone()["c"]
        st["wanted_episodes"] = conn.execute("SELECT COUNT(*) c FROM wanted").fetchone()["c"]
        user = conn.execute("SELECT id, name, role FROM users WHERE id=?", (user_id,)).fetchone()
        user_pub = None
        if user:
            role = user["role"] if "role" in user.keys() else None
            user_pub = {"id": user["id"], "name": user["name"], "role": role}
        pending = 0
        my_requests = {}
        if family_mode and user_pub:
            from . import family as F
            if user_pub["role"] == "admin":
                pending = F.pending_count()
            if user_pub["role"] in ("admin", "member"):
                my_requests = F.my_request_states(user_id)
        return {
            "family_mode": family_mode,
            "app_version": APP_VERSION,
            "dontcare": dontcare_payload(conn),
            "needs_setup": False,
            "user": user_pub,
            "pending_requests": pending,
            "my_requests": my_requests,
            "status": st,
            "shows": shows_payload(conn, hid),
            "wanted": wanted_payload(conn),
            "upcoming": upcoming_payload(conn),
            "recent": recent_payload(conn),
            "new_since": new_since(conn, user_id),
            "stats": stats_payload(conn),
        }


def note_visit(user_id: int, gap_minutes: int = 30) -> None:
    """A page load. After a 30-minute gap it counts as a new visit, and
    whatever appeared since the previous visit is highlighted as new."""
    now = datetime.now(timezone.utc).timestamp()
    with db() as conn:
        row = conn.execute("SELECT * FROM user_visits WHERE user_id = ?", (user_id,)).fetchone()
        if not row:
            conn.execute(
                "INSERT INTO user_visits (user_id, prev_visit, last_visit, marked_seen) VALUES (?, ?, ?, 0)",
                (user_id, now, now),
            )
            return
        if now - float(row["last_visit"] or 0) > gap_minutes * 60:
            conn.execute("UPDATE user_visits SET prev_visit = last_visit, last_visit = ? WHERE user_id = ?",
                         (now, user_id))
        else:
            conn.execute("UPDATE user_visits SET last_visit = ? WHERE user_id = ?", (now, user_id))


def new_since(conn, user_id: int) -> float:
    row = conn.execute("SELECT * FROM user_visits WHERE user_id = ?", (user_id,)).fetchone()
    if not row:
        return datetime.now(timezone.utc).timestamp()
    return max(float(row["prev_visit"] or 0), float(row["marked_seen"] or 0))


def mark_wanted_seen(user_id: int) -> float:
    now = datetime.now(timezone.utc).timestamp()
    with db() as conn:
        conn.execute(
            "INSERT INTO user_visits (user_id, prev_visit, last_visit, marked_seen) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET marked_seen = excluded.marked_seen",
            (user_id, now, now, now),
        )
    return now


def fill_remaining_statuses(cfg, tv, progress=lambda m, **k: None):
    with db() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT id, imdb_id, tvdb_id FROM shows WHERE in_plex=1 AND (tvmaze_status IS NULL OR tvmaze_status='')"
        )]
    for i, s in enumerate(rows, 1):
        progress(f"Filling library statuses ({i}/{len(rows)})…", current=i, total=len(rows))
        data = tv.lookup(s["imdb_id"], s["tvdb_id"])
        if data:
            with db() as conn:
                conn.execute(
                    "UPDATE shows SET tvmaze_id=?, tvmaze_status=? WHERE id=?",
                    (data.get("id"), data.get("status"), s["id"]),
                )


def run_refresh(cfg, tv, full_status: bool = False) -> dict:
    def progress(msg, current=None, total=None):
        kw = {"message": msg}
        if current is not None:
            kw["progress_current"] = current
        if total is not None:
            kw["progress_total"] = total
        STATE.set(**kw)

    STATE.set(running=True, error="", message="Starting refresh…", progress_current=0, progress_total=0, library_warning="")
    try:
        dumped = dump_libraries(cfg, progress)
        plex_shows, plex_eps = dumped[0], dumped[1]
        choice = dumped[2] if len(dumped) > 2 else {}
        warning = (choice or {}).get("warning") or ""
        STATE.set(library_warning=warning)
        progress(f"Saving {len(plex_shows)} shows…")
        with db() as conn:
            by_rk = upsert_shows(conn, plex_shows, plex_eps)
            store_owned(conn, by_rk, plex_eps)
            if plex_shows and not warning:
                # A complete library read: shows that left the library are no longer "in Plex"
                # (their row, tracking and history stay, so a later return picks them up again).
                for r in conn.execute("SELECT id, plex_rating_key FROM shows WHERE in_plex = 1").fetchall():
                    if r["plex_rating_key"] not in by_rk:
                        conn.execute("UPDATE shows SET in_plex = 0 WHERE id = ?", (r["id"],))
            STATE.set(shows=conn.execute("SELECT COUNT(*) c FROM shows WHERE in_plex=1").fetchone()["c"])
            if warning:
                meta_set(conn, "library_warning", warning)
            else:
                meta_set(conn, "library_warning", "")
            cutoff_ts = int((datetime.now(timezone.utc) - timedelta(days=cfg.days)).timestamp())
            recent_ids = set()
            for s in conn.execute("SELECT id, added_at, last_episode_added_at FROM shows"):
                last = max([x for x in (s["added_at"], s["last_episode_added_at"]) if x], default=0) or 0
                if last >= cutoff_ts:
                    recent_ids.add(s["id"])
            seed_statuses(conn, cfg, tv, recent_ids, progress)
            showlink.relink_orphans(conn)   # TVmaze ids found just now can link more rows
            default_and_apply_picks(conn, cfg, cutoff_ts)

        _import_ratings(cfg, plex_shows, progress)
        try:
            refresh_watch_history(cfg, progress)
        except Exception:
            from .logutil import log_warning
            log_warning("Could not read watch history for linked people; the rest of the refresh still ran.")

        qbit_hits = {}
        if cfg.downloads_active() if hasattr(cfg, "downloads_active") else (not cfg.no_qbit and cfg.qbit_enabled):
            from . import downloaders
            progress(f"Reading downloads from {downloaders.label(cfg)}…")
            items, read_ok = downloaders.list_items_checked(cfg)
            if read_ok:
                with db() as conn:
                    shows = [dict(r) for r in conn.execute("SELECT id, title, year, in_plex FROM shows")]
                files = {(it.get("hash") or ""): it.get("_files") for it in items if it.get("_files")}
                qbit_hits = qbit.build_hits(items, shows, files)
            else:
                qbit_hits = None   # couldn't read the client: keep each episode's last known status

        with db() as conn:
            n_eps = compute_wanted(conn, cfg, tv, qbit_hits, progress)
            try:
                from . import rssfeed
                if rssfeed.enabled(cfg):
                    rssfeed.rebuild_hits(conn)    # new shows may match names already seen
            except Exception:
                traceback.print_exc()
            progress("Checking season premieres, finales, and this week’s episodes…")
            try:
                compute_extras(conn, tv)
            except Exception:
                traceback.print_exc()
            tracked = conn.execute(
                "SELECT COUNT(*) c FROM picks WHERE user_id=? AND track=1", (household_uid(conn),)
            ).fetchone()["c"]
            wanted_shows = conn.execute("SELECT COUNT(DISTINCT show_id) c FROM wanted").fetchone()["c"]
            downloaded = conn.execute("SELECT COUNT(*) c FROM wanted WHERE downloaded=1").fetchone()["c"]
            last = now_local_str()
            meta_set(conn, "last_refresh", last)
            meta_set(conn, "last_refresh_epoch", str(datetime.now(timezone.utc).timestamp()))
            STATE.set(
                last_refresh=last,
                shows=conn.execute("SELECT COUNT(*) c FROM shows").fetchone()["c"],
                tracked=tracked, wanted_shows=wanted_shows,
                wanted_episodes=n_eps, downloaded=downloaded,
            )
            write_exports(conn, cfg)
        enrich_airing_fields(cfg, tv, progress)
        try:
            from . import streaming
            streaming.refresh_my_shows(cfg, tv, progress)
        except Exception:
            traceback.print_exc()
        if full_status:
            fill_remaining_statuses(cfg, tv, progress)
            enrich_airing_fields(cfg, tv, progress)
        try:
            progress("Updating this week’s TVmaze schedule…")
            from . import whatson
            whatson.get_whats_on(cfg, tv, progress=progress, force=True)
        except Exception:
            from .logutil import log_warning
            log_warning("Could not refresh this week’s TVmaze schedule; library refresh still saved.")
        try:
            from . import movies, tmdb
            if tmdb.configured(cfg):
                progress("Checking movie collections…")
                res = movies.refresh_movies(cfg, progress)
                if res.get("collections") is not None:
                    with db() as conn:
                        write_exports(conn, cfg)
        except Exception:
            traceback.print_exc()
        # Only now is everything the page shows saved: say "done" (and bump the revision).
        with STATE.lock:
            STATE.rev += 1
        STATE.set(running=False, message="")
        counts = STATE.snapshot()
        return counts
    except Exception as e:
        STATE.set(running=False, error=type(e).__name__, message=f"Refresh failed: {str(e) if isinstance(e, RuntimeError) else type(e).__name__}")
        raise
    finally:
        if STATE.running:
            STATE.set(running=False)


def _import_ratings(cfg, plex_shows, progress=lambda m, **k: None) -> None:
    """Read star ratings from Plex/Jellyfin (read-only). Off in Settings = forget imported ones."""
    from . import ratings_import as RI
    try:
        if not getattr(cfg, "import_ratings", True):
            with db() as conn:
                RI.clear_all(conn)
            return
        progress("Reading star ratings…")
        RI.import_plex_shows(cfg, plex_shows)
        RI.import_jellyfin(cfg)
    except Exception:
        from .logutil import log_warning
        log_warning("Could not import ratings from the media server; the rest of the refresh still ran.")


def refresh_watch_history(cfg, progress=lambda m, **k: None) -> int:
    """Copy recent Plex views for each Plex account linked to a person (read-only)."""
    from .mediaserver import watch_history
    with db() as conn:
        ids = sorted({int(r["plex_account_id"]) for r in conn.execute(
            "SELECT plex_account_id FROM users WHERE plex_account_id IS NOT NULL AND plex_account_id > 0")})
    n = 0
    for aid in ids:
        progress("Reading watch history…")
        n += refresh_watch_account(cfg, aid)
    with db() as conn:
        if ids:
            conn.execute(f"DELETE FROM plex_watch WHERE account_id NOT IN ({','.join('?' * len(ids))})", ids)
            conn.execute(f"DELETE FROM watch_episodes WHERE account_id NOT IN ({','.join('?' * len(ids))})", ids)
        else:
            conn.execute("DELETE FROM plex_watch")
            conn.execute("DELETE FROM watch_episodes")
    return n


def refresh_watch_account(cfg, aid: int) -> int:
    """Re-read one Plex account's recent views (read-only GET), e.g. right after linking it."""
    from .mediaserver import watch_history_detail
    rows, eps = watch_history_detail(cfg, int(aid))
    with db() as conn:
        conn.execute("DELETE FROM plex_watch WHERE account_id = ?", (int(aid),))
        conn.executemany(
            "INSERT OR REPLACE INTO plex_watch (account_id, kind, rating_key, title, viewed_at) VALUES (?,?,?,?,?)",
            [(int(aid), r["kind"], r["rating_key"], r["title"], r["viewed_at"]) for r in rows])
        # Episode-level history is kept (merged), so progress older than the history window isn't lost.
        conn.executemany(
            "INSERT OR REPLACE INTO watch_episodes (account_id, show_rk, season, episode, viewed_at, duration) VALUES (?,?,?,?,?,?)",
            [(int(aid), e["show_rk"], e["season"], e["episode"], e["viewed_at"], e.get("duration")) for e in eps])
    return len(rows)


def add_tvmaze_show(cfg, tv, tvmaze_id: int, user_id: int = 1, track: bool = True) -> int:
    data = tv.show(int(tvmaze_id))
    if not data:
        raise RuntimeError("TVmaze show not found")
    ext = data.get("externals") or {}
    title = data.get("name") or "Unknown"
    year = int((data.get("premiered") or "0")[:4] or 0) or None
    with db() as conn:
        row = conn.execute("SELECT id FROM shows WHERE tvmaze_id = ?", (int(tvmaze_id),)).fetchone()
        if not row and ext.get("imdb"):
            row = conn.execute("SELECT id FROM shows WHERE imdb_id = ?", (ext.get("imdb"),)).fetchone()
        if not row and ext.get("thetvdb"):
            row = conn.execute("SELECT id FROM shows WHERE CAST(tvdb_id AS TEXT) = ?", (str(ext.get("thetvdb")),)).fetchone()
        if row:
            show_id = row["id"]
            conn.execute(
                "UPDATE shows SET tvmaze_id=?, tvmaze_status=?, title=? WHERE id=?",
                (int(tvmaze_id), data.get("status"), title, show_id),
            )
        else:
            cur = conn.execute(
                """INSERT INTO shows (title, year, tvmaze_id, tvmaze_status, imdb_id, tvdb_id, in_plex, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, 0, ?)""",
                (title, year, int(tvmaze_id), data.get("status"), ext.get("imdb"), ext.get("thetvdb"),
                 datetime.now(timezone.utc).isoformat()),
            )
            show_id = cur.lastrowid
        actor = conn.execute("SELECT name FROM users WHERE id=?", (user_id,)).fetchone()
        uname = actor["name"] if actor else "Me"
        hid = household_uid(conn)
        conn.execute(
            "INSERT OR REPLACE INTO picks (user_id, show_id, track, requested_by) VALUES (?, ?, ?, ?)",
            (hid, show_id, 1 if track else 0, uname),
        )
        if track:
            _clear_dontcare_conn(conn, tvmaze_id=int(tvmaze_id), show_id=show_id)
        compute_wanted(conn, cfg, tv, None, lambda m, **k: None)
        try:
            compute_extras(conn, tv, show_ids=[show_id])
        except Exception:
            traceback.print_exc()
        write_exports(conn, cfg)
    return show_id


def set_track(cfg, tv, show_id: int, track: bool, user_id: int = 1):
    with db() as conn:
        actor = conn.execute("SELECT name FROM users WHERE id=?", (user_id,)).fetchone()
        name = actor["name"] if actor else "Me"
        hid = household_uid(conn)
        conn.execute(
            "INSERT OR REPLACE INTO picks (user_id, show_id, track, requested_by) VALUES (?, ?, ?, ?)",
            (hid, show_id, 1 if track else 0, name),
        )
        if track:
            _clear_dontcare_conn(conn, show_id=show_id)
        compute_wanted(conn, cfg, tv, None, lambda m, **k: None)
        try:
            compute_extras(conn, tv, show_ids=[show_id])
        except Exception:
            traceback.print_exc()
        write_exports(conn, cfg)


def add_ignore(cfg, show_id: int, season: int, episode: int, user_id: int = 1):
    with db() as conn:
        title = conn.execute("SELECT title FROM shows WHERE id=?", (show_id,)).fetchone()["title"]
        conn.execute(
            "INSERT INTO ignores (user_id, show_id, title, season, episode) VALUES (?, ?, ?, ?, ?)",
            (user_id, show_id, title, season, episode),
        )
        conn.execute("DELETE FROM wanted WHERE show_id=? AND season=? AND episode=?", (show_id, season, episode))
        write_exports(conn, cfg)


_IGNORE_UNDO: dict = {}      # token -> {"ids": [...], "rows": [...]}, newest 50 kept
_IGNORE_LOCK = threading.Lock()


def add_ignores_batch(cfg, items: list, user_id: int = 1) -> dict:
    """Ignore exactly these (show_id, season, episode) in one transaction.

    Only the episodes listed are ignored, so episodes that air later still show up.
    Returns an undo token that puts back exactly these rows.
    """
    import secrets as _secrets
    clean = []
    for it in items[:5000]:
        try:
            k = (int(it["show_id"]), int(it["season"]), int(it["episode"]))
        except (KeyError, TypeError, ValueError):
            continue
        if k not in clean:
            clean.append(k)
    if not clean:
        return {"ok": False, "error": "Nothing to ignore."}
    ids, rows = [], []
    with db() as conn:
        titles = {}
        for sid, sn, en in clean:
            if sid not in titles:
                r = conn.execute("SELECT title FROM shows WHERE id=?", (sid,)).fetchone()
                titles[sid] = r["title"] if r else None
            if titles[sid] is None:
                continue
            w = conn.execute("SELECT * FROM wanted WHERE show_id=? AND season=? AND episode=?", (sid, sn, en)).fetchone()
            if w:
                rows.append(dict(w))
            cur = conn.execute(
                "INSERT INTO ignores (user_id, show_id, title, season, episode) VALUES (?, ?, ?, ?, ?)",
                (user_id, sid, titles[sid], sn, en),
            )
            ids.append(cur.lastrowid)
            conn.execute("DELETE FROM wanted WHERE show_id=? AND season=? AND episode=?", (sid, sn, en))
        write_exports(conn, cfg)
    token = _secrets.token_urlsafe(12)
    with _IGNORE_LOCK:
        _IGNORE_UNDO[token] = {"ids": ids, "rows": rows}
        while len(_IGNORE_UNDO) > 50:
            _IGNORE_UNDO.pop(next(iter(_IGNORE_UNDO)))
    return {"ok": True, "ignored": len(ids), "undo": token}


def undo_ignores_batch(cfg, token: str) -> dict:
    token = str(token or "")
    with _IGNORE_LOCK:
        snap = _IGNORE_UNDO.pop(token, None)   # reserved while this undo runs
    if not snap:
        return {"ok": False, "error": "That can’t be undone any more. The episodes come back if you remove them from ignored and refresh."}
    try:
        restored = 0
        with db() as conn:
            q = ",".join("?" * len(snap["ids"])) or "NULL"
            conn.execute(f"DELETE FROM ignores WHERE id IN ({q})", snap["ids"])
            hid = household_uid(conn)
            ignores = list(conn.execute("SELECT * FROM ignores"))
            # Which saved rows may come back (still tracked, not covered by another ignore), per show.
            by_show = {}
            for r in snap["rows"]:
                show = conn.execute("SELECT * FROM shows WHERE id=?", (r["show_id"],)).fetchone()
                if not show:
                    continue
                pick = conn.execute("SELECT track FROM picks WHERE user_id=? AND show_id=?", (hid, show["id"])).fetchone()
                if not pick or not pick["track"] or ignored(ignores, show, r["season"], r["episode"]):
                    continue   # no longer tracked, or another ignore still covers it
                by_show.setdefault(show["id"], (show, []))[1].append(r)
            for sid, (show, rows) in by_show.items():
                owned = [{"parentIndex": o["season"], "index": o["episode"], "title": o["title"],
                          "originallyAvailableAt": o["airdate"]} for o in showlink.owned_rows_for(conn, show)]
                # Match all of this show's candidates against the library together (plus the episodes
                # already in Need to find), so one file can't count for two episodes that share a date.
                eps, seen = [], set()
                cur = [dict(w) for w in conn.execute("SELECT season, episode, name, airdate FROM wanted WHERE show_id=?", (sid,))]
                for r in list(rows) + cur:
                    k = (int(r["season"]), int(r["episode"]))
                    if k in seen:
                        continue
                    seen.add(k)
                    eps.append({"season": k[0], "number": k[1], "name": r.get("name"), "airdate": r.get("airdate") or ""})
                still = {(int(e["season"]), int(e["number"])) for e in find_missing(eps, owned)}
                for r in rows:
                    if (int(r["season"]), int(r["episode"])) not in still:
                        continue   # it's in the library now
                    conn.execute(
                        """INSERT OR REPLACE INTO wanted (show_id, season, episode, name, airdate, downloaded, torrent_name,
                           qstate, qprogress, q_added, q_completed, q_activity)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (r["show_id"], r["season"], r["episode"], r.get("name"), r.get("airdate"),
                         r.get("downloaded") or 0, r.get("torrent_name"), r.get("qstate") or "", r.get("qprogress") or 0,
                         r.get("q_added") or 0, r.get("q_completed") or 0, r.get("q_activity") or 0),
                    )
                    restored += 1
            write_exports(conn, cfg)
    except BaseException:
        with _IGNORE_LOCK:
            _IGNORE_UNDO[token] = snap   # nothing was saved: let them try again
        raise
    return {"ok": True, "restored": restored}


def cache_poster(cfg, show_id: int):
    dest = POSTER_DIR / f"{show_id}.jpg"
    if dest.exists() and dest.stat().st_size > 0:
        return dest
    with db() as conn:
        row = conn.execute("SELECT thumb FROM shows WHERE id=?", (show_id,)).fetchone()
    if not row or not row["thumb"] or not cfg:
        return dest if dest.exists() else None
    POSTER_DIR.mkdir(parents=True, exist_ok=True)
    data = plex_bytes(cfg, row["thumb"])
    if data:
        dest.write_bytes(data)
        return dest
    return None


def _network_name(data) -> str:
    if not data or not isinstance(data, dict):
        return ""
    net = data.get("network") or data.get("webChannel") or {}
    if isinstance(net, dict):
        return (net.get("name") or "").strip()
    return ""


def _next_from_data(data, episodes, today):
    """Return (season, number, name, airdate) for the next episode, if known."""
    emb = (data or {}).get("_embedded") or {}
    nxt = emb.get("nextepisode") if isinstance(emb, dict) else None
    if nxt and nxt.get("season") is not None and nxt.get("number") is not None:
        d = parse_date(nxt.get("airdate"))
        if d and d >= today:
            return int(nxt["season"]), int(nxt["number"]), nxt.get("name") or "", nxt.get("airdate") or d.isoformat()
    upcoming = []
    for e in official_from_tvmaze_eps(episodes or []):
        d = parse_date(e.get("airdate"))
        if d and d >= today:
            upcoming.append(e)
    if upcoming:
        upcoming.sort(key=lambda e: (parse_date(e.get("airdate")), e["season"], e["number"]))
        e = upcoming[0]
        return e["season"], e["number"], e.get("name") or "", e.get("airdate") or ""
    return None


def _cached_show_data(tv, s):
    data = None
    if s["imdb_id"]:
        data, _ = tv._read_cache(f"show-imdb-{s['imdb_id']}")
    if not data and s["tvdb_id"]:
        data, _ = tv._read_cache(f"show-thetvdb-{s['tvdb_id']}")
    if not data and s["tvmaze_id"]:
        data, _ = tv._read_cache(f"show-id-{s['tvmaze_id']}-nextepisode")
        if not data:
            data, _ = tv._read_cache(f"show-id-{s['tvmaze_id']}")
    return data if isinstance(data, dict) else None


def enrich_airing_fields(cfg, tv, progress=lambda m, **k: None):
    """Fill network, next-airing, and (from cache) status for the library card grid."""
    today = date.today()
    try:
        window_start = date(today.year - cfg.years, today.month, today.day)
    except ValueError:
        window_start = date(today.year - cfg.years, today.month, 28)
    with db() as conn:
        rows = [dict(r) for r in conn.execute("SELECT * FROM shows")]
    total = len(rows)
    for i, s in enumerate(rows, 1):
        if i == 1 or i % 50 == 0 or i == total:
            progress(f"Updating airing cards ({i}/{total})…", current=i, total=total)
        data = _cached_show_data(tv, s)
        if not data and not s.get("tvmaze_status") and (s.get("imdb_id") or s.get("tvdb_id")):
            # Live lookup only when we still have no status (needed to list running shows).
            data = tv.lookup(s.get("imdb_id"), s.get("tvdb_id"))
        status = (data or {}).get("status") or s.get("tvmaze_status") or ""
        tid = (data or {}).get("id") or s.get("tvmaze_id")
        episodes = []
        if tid:
            ep_cached, fresh = tv._read_cache(f"episodes-{int(tid)}")
            if isinstance(ep_cached, list):
                episodes = ep_cached
        nxt = _next_from_data(data, episodes, today)
        # For running shows with no next date, try a small embed fetch (cached).
        if is_active_status(status) and not nxt and tid:
            embedded = tv.show(int(tid), embed="nextepisode")
            if embedded:
                data = embedded
                nxt = _next_from_data(embedded, episodes, today)
                if embedded.get("status"):
                    status = embedded.get("status") or status
        network = _network_name(data) or (s.get("network") or "")
        try:
            rt = int((data or {}).get("averageRuntime") or (data or {}).get("runtime") or 0) or None
        except (TypeError, ValueError):
            rt = None
        if rt:
            with db() as conn:
                conn.execute("UPDATE shows SET runtime = ? WHERE id = ?", (rt, s["id"]))
        missing_n = s.get("missing_count")
        if episodes:
            official = official_from_tvmaze_eps(episodes)
            window = []
            for e in official:
                d = parse_date(e.get("airdate"))
                if d and window_start <= d <= today:
                    window.append(e)
            with db() as conn:
                owned_rows = showlink.owned_rows_for(conn, s)
                ignores = list(conn.execute("SELECT * FROM ignores"))
            owned = [{
                "parentIndex": r["season"],
                "index": r["episode"],
                "title": r["title"],
                "originallyAvailableAt": r["airdate"],
            } for r in owned_rows]
            missing_n = sum(
                1 for e in find_missing(window, owned)
                if not ignored(ignores, s, e["season"], e["number"])
            )
        with db() as conn:
            conn.execute(
                """UPDATE shows SET tvmaze_id = COALESCE(?, tvmaze_id),
                   tvmaze_status = COALESCE(?, tvmaze_status),
                   network = ?, next_season = ?, next_episode = ?,
                   next_name = ?, next_airdate = ?, missing_count = ? WHERE id = ?""",
                (
                    int(tid) if tid else None,
                    status or None,
                    network or "",
                    nxt[0] if nxt else None,
                    nxt[1] if nxt else None,
                    nxt[2] if nxt else "",
                    nxt[3] if nxt else "",
                    missing_n,
                    s["id"],
                ),
            )


# ---------------------------------------------------------------------------
# Don't care: a household-wide hide list keyed by TVmaze id (or by the local
# show id for library shows TVmaze could not match). Hidden shows disappear
# from every view except the Don't care filter.


def _dontcare_key(tvmaze_id=None, show_id=None) -> str:
    if tvmaze_id:
        return f"t:{int(tvmaze_id)}"
    if show_id:
        return f"s:{int(show_id)}"
    raise ValueError("A TVmaze id or show id is required.")


def _clear_dontcare_conn(conn, tvmaze_id=None, show_id=None) -> None:
    tids, sids = set(), set()
    if tvmaze_id:
        tids.add(int(tvmaze_id))
        for r in conn.execute("SELECT id FROM shows WHERE tvmaze_id = ?", (int(tvmaze_id),)):
            sids.add(int(r["id"]))
    if show_id:
        sids.add(int(show_id))
        row = conn.execute("SELECT tvmaze_id FROM shows WHERE id = ?", (int(show_id),)).fetchone()
        if row and row["tvmaze_id"]:
            tids.add(int(row["tvmaze_id"]))
    for t in tids:
        conn.execute("DELETE FROM dontcare WHERE key = ? OR tvmaze_id = ?", (f"t:{t}", t))
    for sid in sids:
        conn.execute("DELETE FROM dontcare WHERE key = ? OR show_id = ?", (f"s:{sid}", sid))


def set_dontcare(cfg, tv, tvmaze_id=None, show_id=None, title="", network="", is_streaming=False) -> dict:
    tvmaze_id = int(tvmaze_id) if tvmaze_id else None
    show_id = int(show_id) if show_id else None
    title = (title or "").strip()[:200]
    network = (network or "").strip()[:80]
    with db() as conn:
        if show_id and not tvmaze_id:
            row = conn.execute("SELECT tvmaze_id, title, network FROM shows WHERE id = ?", (show_id,)).fetchone()
            if row:
                tvmaze_id = int(row["tvmaze_id"]) if row["tvmaze_id"] else None
                title = title or (row["title"] or "")
                network = network or (row["network"] or "")
        if tvmaze_id and not show_id:
            row = conn.execute("SELECT id, title, network FROM shows WHERE tvmaze_id = ?", (tvmaze_id,)).fetchone()
            if row:
                show_id = int(row["id"])
                title = title or (row["title"] or "")
                network = network or (row["network"] or "")
        key = _dontcare_key(tvmaze_id, show_id)
        _clear_dontcare_conn(conn, tvmaze_id=tvmaze_id, show_id=show_id)
        conn.execute(
            """INSERT OR REPLACE INTO dontcare (key, tvmaze_id, show_id, title, network, is_streaming, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (key, tvmaze_id, show_id, title or "Unknown show", network, 1 if is_streaming else 0, now_local_str()),
        )
        was_tracked = False
        if show_id:
            hid = household_uid(conn)
            cur = conn.execute(
                "SELECT track FROM picks WHERE user_id = ? AND show_id = ?", (hid, show_id)
            ).fetchone()
            was_tracked = bool(cur and cur["track"])
            conn.execute(
                "INSERT OR REPLACE INTO picks (user_id, show_id, track, requested_by) VALUES (?, ?, 0, ?)",
                (hid, show_id, "Me"),
            )
        if was_tracked:
            compute_wanted(conn, cfg, tv, None, lambda m, **k: None)
            write_exports(conn, cfg)
    return {"key": key, "tvmaze_id": tvmaze_id, "show_id": show_id, "was_tracked": was_tracked}


def clear_dontcare(tvmaze_id=None, show_id=None) -> None:
    with db() as conn:
        _clear_dontcare_conn(
            conn,
            tvmaze_id=int(tvmaze_id) if tvmaze_id else None,
            show_id=int(show_id) if show_id else None,
        )


def dontcare_payload(conn) -> list:
    out = []
    for r in conn.execute("SELECT * FROM dontcare ORDER BY created_at DESC, title COLLATE NOCASE"):
        show = None
        if r["show_id"]:
            show = conn.execute(
                "SELECT id, in_plex, thumb, network, title FROM shows WHERE id = ?", (r["show_id"],)
            ).fetchone()
        out.append({
            "key": r["key"],
            "tvmaze_id": r["tvmaze_id"],
            "show_id": r["show_id"],
            "title": (show["title"] if show else None) or r["title"] or "Unknown show",
            "network": r["network"] or ((show["network"] if show else "") or ""),
            "is_streaming": bool(r["is_streaming"]),
            "in_plex": bool(show and show["in_plex"]),
            "plex_poster": bool(show and show["thumb"]),
            "created_at": r["created_at"] or "",
        })
    return out
