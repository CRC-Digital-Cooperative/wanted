"""Per-person viewing progress for What to watch and the Planner (all local data).

Progress comes from episode-level watch history for people linked to a Plex/Jellyfin
user (watch_episodes), else from the household's played state on the server (owned.*).
Nothing here contacts anything; it only reads wanted.db.
"""
from __future__ import annotations

import json
import time
from typing import Optional

from .db import db

DAY = 86400
SLACK_MIN = 3            # a 32-minute episode still "fits" in 30 minutes
OPEN_EPISODE_CAP = 240   # "3 hr+" plans up to 4 hours of episodes
BUDGETS = {"30": 30, "60": 60, "120": 120, "180": 180}

# Mood chips -> genre names (Plex and Jellyfin use TMDB's genre names) and TMDB genre ids.
MOODS = {
    "funny": {"names": {"comedy", "sitcom"}, "movie": {35}, "tv": {35}},
    "scary": {"names": {"horror", "thriller", "mystery", "suspense"}, "movie": {27, 53, 9648}, "tv": {9648}},
    "chill": {"names": {"documentary", "reality", "romance", "music", "travel", "food", "talk", "talk show",
                        "game show", "home and garden"}, "movie": {99, 10749, 10402}, "tv": {99, 10764, 10767}},
    "family": {"names": {"family", "animation", "kids", "children"}, "movie": {10751, 16}, "tv": {10751, 16, 10762}},
    "action": {"names": {"action", "adventure", "action & adventure", "war", "war & politics", "western"},
               "movie": {28, 12, 10752, 37}, "tv": {10759, 10768, 37}},
    "drama": {"names": {"drama"}, "movie": {18}, "tv": {18}},
}
MOOD_LABELS = {"funny": "Funny", "scary": "Scary", "chill": "Chill", "family": "Family", "action": "Action", "drama": "Drama"}


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------
def parse_budget(v) -> tuple:
    """"30"/"60"/"120"/"180" -> (minutes, open_ended). "" or "any" -> (None, False)."""
    v = str(v or "").strip().lower()
    if v in BUDGETS:
        return BUDGETS[v], v == "180"
    return None, False


def fmt_minutes(m) -> str:
    m = int(round(m or 0))
    if m < 60:
        return f"{m}m"
    h, r = divmod(m, 60)
    return f"{h}h {r}m" if r else f"{h}h"


def ep_label(s, e) -> str:
    return f"S{int(s)}E{int(e)}"


def range_label(eps: list) -> str:
    if not eps:
        return ""
    a, b = eps[0], eps[-1]
    if len(eps) == 1:
        return ep_label(a["season"], a["episode"])
    if a["season"] == b["season"]:
        return f"{ep_label(a['season'], a['episode'])}–E{int(b['episode'])}"
    return f"{ep_label(a['season'], a['episode'])}–{ep_label(b['season'], b['episode'])}"


def genres_of(raw) -> list:
    if isinstance(raw, list):
        return raw
    try:
        v = json.loads(raw or "[]")
        return [str(x) for x in v] if isinstance(v, list) else []
    except (TypeError, ValueError):
        return []


def mood_match(mood: str, genre_names=(), genre_ids=(), kind: str = "movie") -> bool:
    m = MOODS.get(mood or "")
    if not m:
        return True
    if any(str(g).strip().lower() in m["names"] for g in genre_names or []):
        return True
    ids = m["tv" if kind in ("tv", "show") else "movie"]
    return any(int(g) in ids for g in genre_ids or [] if str(g).isdigit())


def movie_fits(runtime_min, budget: Optional[int], open_ended: bool) -> bool:
    if budget is None or open_ended:
        return True
    return bool(runtime_min) and runtime_min <= budget + SLACK_MIN


def fit_episodes(eps: list, start: int, budget: Optional[int], open_ended: bool = False) -> list:
    """Next episodes from eps[start] that fit the time. No time chosen -> just the next one.
    Each ep has "minutes". An episode longer than the time never fits."""
    if start is None or start >= len(eps):
        return []
    if budget is None:
        return [eps[start]]
    cap = max(budget, OPEN_EPISODE_CAP) if open_ended else budget + SLACK_MIN
    out, used = [], 0
    for ep in eps[start:]:
        m = ep["minutes"] or 0
        if used + m > cap:
            break
        out.append(ep)
        used += m
    return out


def total_minutes(eps: list) -> int:
    return int(sum(e["minutes"] or 0 for e in eps))


# ---------------------------------------------------------------------------
# library episodes with runtimes
# ---------------------------------------------------------------------------
def show_episodes(conn, show_ids=None) -> dict:
    """{show_id: [{season, episode, title, minutes, estimated, view_count, last_viewed_at}]} in order.
    Runtime: the media server's duration, else the show's other episodes, else TVmaze's average."""
    where, args = "", []
    if show_ids is not None:
        ids = [int(i) for i in show_ids] or [-1]
        where, args = f" AND o.show_id IN ({','.join('?' * len(ids))})", ids
    rows = conn.execute(
        "SELECT o.show_id, o.season, o.episode, o.title, o.duration, o.view_count, o.last_viewed_at, s.runtime "
        "FROM owned o JOIN shows s ON s.id = o.show_id WHERE o.season > 0 AND o.episode IS NOT NULL" + where +
        " ORDER BY o.show_id, o.season, o.episode", args).fetchall()
    out = {}
    for r in rows:
        lst = out.setdefault(r["show_id"], [])
        if lst and (lst[-1]["season"], lst[-1]["episode"]) == (r["season"], r["episode"]):
            # Duplicate files of one episode: one entry, watched if any copy was watched.
            e = lst[-1]
            e["view_count"] = max(e["view_count"], int(r["view_count"] or 0))
            e["last_viewed_at"] = max(e["last_viewed_at"], int(r["last_viewed_at"] or 0))
            if not e["secs"] and r["duration"]:
                e["secs"] = int(r["duration"])
            continue
        lst.append({"season": int(r["season"]), "episode": int(r["episode"]), "title": r["title"] or "",
                    "secs": int(r["duration"]) if r["duration"] else None, "show_rt": r["runtime"],
                    "view_count": int(r["view_count"] or 0), "last_viewed_at": int(r["last_viewed_at"] or 0)})
    for sid, lst in out.items():
        known = sorted(e["secs"] for e in lst if e["secs"])
        median = known[len(known) // 2] / 60 if known else None
        for e in lst:
            if e["secs"]:
                e["minutes"], e["estimated"] = max(1, round(e["secs"] / 60)), False
            elif median:
                e["minutes"], e["estimated"] = round(median), True
            elif e["show_rt"]:
                e["minutes"], e["estimated"] = int(e["show_rt"]), True
            else:
                e["minutes"], e["estimated"] = 30, True
            del e["secs"], e["show_rt"]
    if show_ids is None or any(int(i) < 0 for i in show_ids):
        from . import streaming as ST
        mine = ST.episode_map(conn)
        out.update(mine if show_ids is None else {k: v for k, v in mine.items() if k in {int(i) for i in show_ids}})
    return out


def show_meta(conn) -> dict:
    """{show_id: row} for library shows and My shows (negative ids)."""
    from . import streaming as ST
    out = {r["id"]: dict(r, network="", poster=f"/api/poster/{r['id']}" if r["thumb"] else "") for r in conn.execute(
        "SELECT id, title, year, thumb, tvmaze_id, tvdb_id, tmdb_id, genres FROM shows")}
    out.update(ST.show_meta(conn))
    return out


# ---------------------------------------------------------------------------
# progress per person
# ---------------------------------------------------------------------------
def member_progress(conn, members: list, ep_map: Optional[dict] = None) -> dict:
    """{member: {show_id: {"watched": {(s, e): ts}, "first": ts, "last": ts}}}."""
    members = [int(m) for m in members]
    if not members:
        return {}
    accounts = {r["id"]: r["plex_account_id"] for r in conn.execute(
        f"SELECT id, plex_account_id FROM users WHERE id IN ({','.join('?' * len(members))})", members)}
    by_rk = {r["plex_rating_key"]: r["id"] for r in conn.execute(
        "SELECT id, plex_rating_key FROM shows WHERE plex_rating_key IS NOT NULL")}
    household = None
    out = {}
    from . import streaming as ST
    manual = ST.progress_rows(conn, members)
    for m in members:
        prog = {}
        aid = accounts.get(m)
        if aid:
            for w in conn.execute("SELECT show_rk, season, episode, viewed_at FROM watch_episodes WHERE account_id = ?", (int(aid),)):
                sid = by_rk.get(w["show_rk"])
                if sid is None:
                    continue
                p = prog.setdefault(sid, {"watched": {}})
                p["watched"][(int(w["season"]), int(w["episode"]))] = int(w["viewed_at"])
        else:
            if household is None:
                household = {}
                em = ep_map if ep_map is not None else show_episodes(conn)
                for sid, eps in em.items():
                    seen = {(e["season"], e["episode"]): e["last_viewed_at"] for e in eps if e["view_count"] > 0}
                    if seen:
                        household[sid] = {"watched": seen}
            prog = {sid: {"watched": dict(p["watched"])} for sid, p in household.items()}
        for sid, w in (manual.get(m) or {}).items():
            prog.setdefault(sid, {"watched": {}})["watched"].update(w)
        for p in prog.values():
            ts = [t for t in p["watched"].values() if t]
            p["first"], p["last"] = (min(ts), max(ts)) if ts else (0, 0)
        out[m] = prog
    return out


def position(p: Optional[dict]):
    if not p or not p["watched"]:
        return None
    return max(p["watched"])


def next_index(eps: list, pos) -> Optional[int]:
    """Index of the first owned episode after pos (None = caught up). pos None = from the start."""
    if not eps:
        return None
    if pos is None:
        return 0
    for i, e in enumerate(eps):
        if (e["season"], e["episode"]) > pos:
            return i
    return None


def group_next(eps: list, prog: dict, members: list, show_id: int) -> Optional[int]:
    """Where the group picks up: after the furthest-behind person who has started it."""
    started = [position(prog.get(m, {}).get(show_id)) for m in members]
    started = [p for p in started if p is not None]
    return next_index(eps, min(started) if started else None)


# ---------------------------------------------------------------------------
# unfinished shows, bumps
# ---------------------------------------------------------------------------
def states(conn, members: list) -> dict:
    if not members:
        return {}
    return {(r["user_id"], r["show_id"]): (r["state"], int(r["until"] or 0)) for r in conn.execute(
        f"SELECT * FROM unfinished_state WHERE user_id IN ({','.join('?' * len(members))})", list(members))}


def in_progress(prog: dict, ep_map: dict, member: int) -> dict:
    """{show_id: next_index} for shows this person started and hasn't caught up on."""
    out = {}
    for sid, p in (prog.get(member) or {}).items():
        eps = ep_map.get(sid) or []
        i = next_index(eps, position(p))
        if i is not None and p["watched"]:
            out[sid] = i
    return out


def unfinished(conn, members: list, days: int, now: Optional[float] = None, ep_map=None, prog=None,
               titles: Optional[dict] = None, max_age_days: int = 365) -> list:
    """Shows someone picked started and left: no progress for `days` (but some within the last year, so
    long-abandoned shows don't nag). Snoozed/dropped/kept ones are skipped. Most recently left first."""
    now = time.time() if now is None else now
    ep_map = ep_map if ep_map is not None else show_episodes(conn)
    prog = prog if prog is not None else member_progress(conn, members, ep_map)
    st = states(conn, members)
    titles = titles if titles is not None else {k: v["title"] for k, v in show_meta(conn).items()}
    found = {}
    for m in members:
        for sid, i in in_progress(prog, ep_map, m).items():
            p = prog[m][sid]
            if not p["last"] or now - p["last"] < days * DAY or now - p["last"] > max_age_days * DAY:
                continue
            state, until = st.get((m, sid), ("", 0))
            if state == "dropped" or (state in ("snooze", "keep") and until > now):
                continue
            f = found.setdefault(sid, {"show_id": sid, "title": titles.get(sid, ""), "members": [], "last": 0, "next": {}})
            f["members"].append(m)
            f["last"] = max(f["last"], p["last"])
            f["next"][m] = i
    out = []
    for sid, f in found.items():
        eps = ep_map.get(sid) or []
        i = min(f["next"].values())
        rest = eps[i:]
        out.append({"show_id": sid, "title": f["title"], "members": f["members"], "last": f["last"],
                    "days": int((now - f["last"]) // DAY), "next": ep_label(eps[i]["season"], eps[i]["episode"]),
                    "remaining": len(rest), "remaining_minutes": total_minutes(rest)})
    out.sort(key=lambda x: -x["last"])
    return _dedupe_titles(out)


def _dedupe_titles(items: list) -> list:
    """A show split over two library entries shows once (the most recent one)."""
    seen, out = set(), []
    for it in items:
        k = (it.get("title") or "").strip().lower() or it["show_id"]
        if k in seen:
            continue
        seen.add(k)
        out.append(it)
    return out


def record_bumps(conn, members: list, days: int, now: Optional[float] = None, ep_map=None, prog=None) -> int:
    """Show B started around the time show A stalled (A then sat unfinished for `days`): B bumped A."""
    now = time.time() if now is None else now
    ep_map = ep_map if ep_map is not None else show_episodes(conn)
    prog = prog if prog is not None else member_progress(conn, members, ep_map)
    n = 0
    for m in members:
        mine = prog.get(m) or {}
        open_ = in_progress(prog, ep_map, m)
        for a in open_:
            ta = mine[a]["last"]
            if not ta or now - ta < days * DAY:
                continue
            for b, pb in mine.items():
                if b == a or not pb["first"]:
                    continue
                if ta - DAY < pb["first"] <= ta + days * DAY and pb["last"] > ta:
                    cur = conn.execute("INSERT OR IGNORE INTO bumps (user_id, winner_show, loser_show, at) VALUES (?,?,?,?)",
                                       (m, b, a, int(pb["first"])))
                    n += cur.rowcount or 0
    return n


def bump_stats(conn) -> dict:
    """{show_id: {"wins": n, "losses": n}} across everyone."""
    out = {}
    for r in conn.execute("SELECT winner_show w, loser_show l FROM bumps"):
        out.setdefault(r["w"], {"wins": 0, "losses": 0})["wins"] += 1
        out.setdefault(r["l"], {"wins": 0, "losses": 0})["losses"] += 1
    return out


def bump_factor(stats: dict, show_id) -> float:
    s = stats.get(show_id)
    if not s:
        return 1.0
    return (1 + 0.1 * min(s["wins"], 3)) * (1 - 0.08 * min(s["losses"], 3))


def bumped_list(conn, members: list, names: dict, limit: int = 8) -> list:
    if not members:
        return []
    titles = {k: v["title"] for k, v in show_meta(conn).items()}
    rows = conn.execute(
        f"SELECT user_id, at, winner_show, loser_show FROM bumps WHERE user_id IN ({','.join('?' * len(members))}) "
        "ORDER BY at DESC LIMIT ?", list(members) + [limit * 3]).fetchall()
    out, seen = [], set()
    for r in rows:
        w, l = titles.get(r["winner_show"]), titles.get(r["loser_show"])
        if not w or not l or (w, l) in seen:
            continue
        seen.add((w, l))
        out.append({"who": names.get(r["user_id"], ""), "winner": w, "loser": l, "at": r["at"]})
    return out[:limit]


def set_state(user_ids: list, show_id: int, state: str, days: int = 0) -> None:
    if state not in ("keep", "snooze", "dropped", "clear"):
        raise ValueError("Unknown choice.")
    now = int(time.time())
    with db() as conn:
        for u in user_ids:
            if state == "clear":
                conn.execute("DELETE FROM unfinished_state WHERE user_id = ? AND show_id = ?", (int(u), int(show_id)))
                continue
            conn.execute("INSERT OR REPLACE INTO unfinished_state (user_id, show_id, state, until, updated_at) VALUES (?,?,?,?,?)",
                         (int(u), int(show_id), state, now + days * DAY if days else 0, now))


def dropped_shows(conn, members: list) -> set:
    if not members:
        return set()
    return {r["show_id"] for r in conn.execute(
        f"SELECT show_id FROM unfinished_state WHERE state = 'dropped' AND user_id IN ({','.join('?' * len(members))})", list(members))}


# ---------------------------------------------------------------------------
# Not tonight
# ---------------------------------------------------------------------------
def snooze(user_ids: list, kind: str, ref: str, days: int = 3) -> None:
    if kind not in ("show", "movie") or not ref or len(str(ref)) > 80:
        raise ValueError("Pick a title.")
    until = int(time.time()) + days * DAY
    with db() as conn:
        for u in user_ids:
            conn.execute("INSERT OR REPLACE INTO wtw_snooze (user_id, kind, ref, until) VALUES (?,?,?,?)", (int(u), kind, str(ref), until))


def snoozed(conn, members: list, now: Optional[float] = None) -> set:
    now = time.time() if now is None else now
    if not members:
        return set()
    return {(r["kind"], r["ref"]) for r in conn.execute(
        f"SELECT kind, ref FROM wtw_snooze WHERE until > ? AND user_id IN ({','.join('?' * len(members))})", [int(now)] + list(members))}


# ---------------------------------------------------------------------------
# Next up + weekly recap
# ---------------------------------------------------------------------------
def next_up(conn, members: list, ep_map: dict, prog: dict, budget=None, open_ended=False, limit: int = 8,
            exclude: Optional[set] = None) -> list:
    shows = show_meta(conn)
    exclude = exclude or set()
    seen = {}
    for m in members:
        for sid in in_progress(prog, ep_map, m):
            seen[sid] = max(seen.get(sid, 0), prog[m][sid]["last"])
    out = []
    titles_seen = set()
    for sid, last in sorted(seen.items(), key=lambda x: -x[1]):
        if sid in exclude or sid not in shows:
            continue
        tkey = (shows[sid]["title"] or "").strip().lower()
        if tkey in titles_seen:
            continue
        eps = ep_map.get(sid) or []
        i = group_next(eps, prog, members, sid)
        fit = fit_episodes(eps, i, budget, open_ended)
        if not fit:
            continue
        titles_seen.add(tkey)   # only once it fits, so an older copy that fits can still show
        s = shows[sid]
        out.append({"show_id": sid, "title": s["title"], "year": s["year"], "poster": s["poster"], "mine": sid < 0,
                    "network": s.get("network") or "",
                    "tvmaze_id": s["tvmaze_id"], "tvdb_id": s["tvdb_id"], "tmdb_id": s["tmdb_id"],
                    "episodes": [ep_label(e["season"], e["episode"]) for e in fit], "range": range_label(fit),
                    "count": len(fit), "minutes": total_minutes(fit), "estimated": any(e["estimated"] for e in fit),
                    "first_title": fit[0]["title"], "last": last,
                    "remaining": len(eps) - i, "genres": genres_of(s["genres"])})
        if len(out) >= limit:
            break
    return out


def recap(conn, member: int, ep_map: dict, prog: dict, now: Optional[float] = None, days: int = 7) -> dict:
    """Last 7 days for one person: minutes watched, shows finished, top genre. Local data only."""
    now = time.time() if now is None else now
    since = now - days * DAY
    meta = show_meta(conn)
    genres = {k: genres_of(v["genres"]) for k, v in meta.items()}
    titles = {k: v["title"] for k, v in meta.items()}
    minutes, by_genre, finished, eps_n, movies_n = 0, {}, [], 0, 0
    for sid, p in (prog.get(member) or {}).items():
        eps = {(e["season"], e["episode"]): e for e in ep_map.get(sid) or []}
        got = [(k, t) for k, t in p["watched"].items() if t and t >= since]
        for k, _t in got:
            m = eps[k]["minutes"] if k in eps else 30
            minutes += m
            eps_n += 1
            for g in genres.get(sid) or []:
                by_genre[g] = by_genre.get(g, 0) + m
        order = list(eps)
        if got and order and order[-1] in p["watched"] and p["watched"][order[-1]] >= since \
                and all(k in p["watched"] for k in order):
            finished.append(titles.get(sid, ""))
    acc = conn.execute("SELECT plex_account_id FROM users WHERE id = ?", (int(member),)).fetchone()
    aid = acc["plex_account_id"] if acc else None
    if aid:
        mrows = conn.execute("SELECT m.duration, m.genres FROM plex_watch w JOIN movies_owned m ON m.rating_key = w.rating_key "
                             "WHERE w.account_id = ? AND w.kind = 'movie' AND w.viewed_at >= ?", (int(aid), int(since))).fetchall()
    else:
        mrows = conn.execute("SELECT duration, genres FROM movies_owned WHERE last_viewed_at >= ?", (int(since),)).fetchall()
    mrows = list(mrows) + [{"duration": (r["runtime"] or 0) * 60, "genres": r["genres"]} for r in conn.execute(
        "SELECT t.runtime, t.genres FROM my_watched w JOIN my_titles t ON t.id = w.my_id "
        "WHERE w.user_id = ? AND w.season = 0 AND t.kind = 'movie' AND w.at >= ?", (int(member), int(since)))]
    for r in mrows:
        m = round((r["duration"] or 0) / 60) or 100
        minutes += m
        movies_n += 1
        for g in genres_of(r["genres"]):
            by_genre[g] = by_genre.get(g, 0) + m
    top = max(by_genre.items(), key=lambda x: x[1])[0] if by_genre else ""
    return {"minutes": int(minutes), "hours": round(minutes / 60, 1), "episodes": eps_n, "movies": movies_n,
            "finished": sorted(f for f in finished if f), "top_genre": top}
