"""Ratings, "Rate these", For You recommendations, and Movies → Discover.

Everything here reads Plex data that refresh already copied into SQLite
(Plex itself is never written to). TMDB is only called when a TMDB key is
set, page 1 only, and every response is cached on disk (a week for
recommendation lists, a day for Discover pages, a month for genres).
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from datetime import date
from typing import Optional

from . import certs as C
from . import tmdb as T
from .db import db, household_uid
from .util import norm_title

MAX_SEEDS = 8          # liked titles per person used as seeds (newest first)
MAX_NEG = 4            # disliked titles per person checked for "near a 1-2 star" penalties
MAX_RESULTS = 36


# ---------------------------------------------------------------------------
# ratings
# ---------------------------------------------------------------------------
def _clean_ref(kind: str, ref) -> str:
    ref = str(ref or "").strip()
    if kind == "show":
        if not ref.isdigit():
            raise ValueError("Pick a show to rate.")
        return ref
    if kind == "movie":
        # rk:<key> is a library item with no TMDB id: digits on Plex, a hex id on Jellyfin.
        if ref.isdigit() or (ref.startswith("rk:") and re.fullmatch(r"[0-9A-Za-z-]{1,64}", ref[3:])):
            return ref
        raise ValueError("Pick a movie to rate.")
    raise ValueError("Ratings are for shows and movies.")


def _title_for(conn, kind: str, ref: str) -> dict:
    if kind == "show":
        r = conn.execute("SELECT title, year, tmdb_id FROM shows WHERE id = ?", (int(ref),)).fetchone()
        if not r:
            raise ValueError("That show isn’t in Wanted. Refresh and try again.")
        tid = str(r["tmdb_id"] or "")
        return {"title": r["title"], "year": r["year"], "tmdb_id": int(tid) if tid.isdigit() else None}
    if ref.startswith("rk:"):
        r = conn.execute("SELECT title, year, tmdb_id FROM movies_owned WHERE rating_key = ?", (ref[3:],)).fetchone()
    else:
        r = conn.execute("SELECT title, year, tmdb_id FROM movies_owned WHERE tmdb_id = ?", (int(ref),)).fetchone()
        if not r:
            r = conn.execute("SELECT title, year, tmdb_id FROM tmdb_meta WHERE kind='movie' AND tmdb_id = ?",
                             (int(ref),)).fetchone()
    if not r:
        raise ValueError("That movie isn’t in Wanted. Refresh movies and try again.")
    return {"title": r["title"], "year": r["year"], "tmdb_id": r["tmdb_id"] if r["tmdb_id"] else (int(ref) if ref.isdigit() else None)}


def _canon_ref(kind: str, ref: str) -> str:
    """Movies are keyed by TMDB id when Plex knows it, so "rk:123" and "603" can't both get rated."""
    if kind == "movie" and ref.startswith("rk:"):
        with db() as conn:
            r = conn.execute("SELECT tmdb_id FROM movies_owned WHERE rating_key = ?", (ref[3:],)).fetchone()
        if r and r["tmdb_id"]:
            return str(int(r["tmdb_id"]))
    return ref


def migrate_movie_refs(conn) -> int:
    """Ratings and skips saved as "rk:<Plex key>" move to the TMDB id once the movie has one,
    so the same movie isn't offered again or rated twice. If both exist, the newer rating wins."""
    moved = 0
    pairs = conn.execute(
        "SELECT rating_key, tmdb_id FROM movies_owned WHERE tmdb_id IS NOT NULL AND rating_key IS NOT NULL").fetchall()
    for p in pairs:
        old, new = f"rk:{p['rating_key']}", str(int(p["tmdb_id"]))
        for r in conn.execute("SELECT * FROM ratings WHERE kind='movie' AND ref=?", (old,)).fetchall():
            cur = conn.execute("SELECT rated_at FROM ratings WHERE user_id=? AND kind='movie' AND ref=?",
                               (r["user_id"], new)).fetchone()
            if not cur or float(cur["rated_at"] or 0) < float(r["rated_at"] or 0):
                conn.execute("DELETE FROM ratings WHERE user_id=? AND kind='movie' AND ref=?", (r["user_id"], new))
                conn.execute("UPDATE ratings SET ref=?, tmdb_id=? WHERE user_id=? AND kind='movie' AND ref=?",
                             (new, int(new), r["user_id"], old))
            else:
                conn.execute("DELETE FROM ratings WHERE user_id=? AND kind='movie' AND ref=?", (r["user_id"], old))
            moved += 1
        conn.execute("UPDATE OR IGNORE rate_skips SET ref=? WHERE kind='movie' AND ref=?", (new, old))
        conn.execute("DELETE FROM rate_skips WHERE kind='movie' AND ref=?", (old,))
        # Imported ratings move too, so an app rating and its imported fallback keep the same ref
        # (otherwise the movie shows twice). If both refs were imported, the newer import wins.
        for r in conn.execute("SELECT * FROM imported_ratings WHERE kind='movie' AND ref=?", (old,)).fetchall():
            cur = conn.execute("SELECT imported_at FROM imported_ratings WHERE user_id=? AND kind='movie' AND ref=?",
                               (r["user_id"], new)).fetchone()
            if not cur or float(cur["imported_at"] or 0) < float(r["imported_at"] or 0):
                conn.execute("DELETE FROM imported_ratings WHERE user_id=? AND kind='movie' AND ref=?", (r["user_id"], new))
                conn.execute("UPDATE imported_ratings SET ref=?, tmdb_id=? WHERE user_id=? AND kind='movie' AND ref=?",
                             (new, int(new), r["user_id"], old))
            else:
                conn.execute("DELETE FROM imported_ratings WHERE user_id=? AND kind='movie' AND ref=?", (r["user_id"], old))
    return moved


def set_rating(user_id: int, kind: str, ref, stars: int) -> dict:
    ref = _canon_ref(kind, _clean_ref(kind, ref))
    try:
        stars = int(stars)
    except (TypeError, ValueError):
        raise ValueError("Pick 1 to 5 stars.")
    if stars < 0 or stars > 5:
        raise ValueError("Pick 1 to 5 stars.")
    with db() as conn:
        if stars == 0:
            conn.execute("DELETE FROM ratings WHERE user_id=? AND kind=? AND ref=?", (user_id, kind, ref))
            return {"kind": kind, "ref": ref, "stars": 0}
        meta = _title_for(conn, kind, ref)
        conn.execute(
            "INSERT OR REPLACE INTO ratings (user_id, kind, ref, stars, title, year, tmdb_id, rated_at) VALUES (?,?,?,?,?,?,?,?)",
            (user_id, kind, ref, stars, meta["title"], meta["year"], meta["tmdb_id"], time.time()))
        conn.execute("DELETE FROM rate_skips WHERE user_id=? AND kind=? AND ref=?", (user_id, kind, ref))
    return {"kind": kind, "ref": ref, "stars": stars}


def skip_rating(user_id: int, kind: str, ref, undo: bool = False) -> None:
    ref = _canon_ref(kind, _clean_ref(kind, ref))
    with db() as conn:
        if undo:
            conn.execute("DELETE FROM rate_skips WHERE user_id=? AND kind=? AND ref=?", (user_id, kind, ref))
        else:
            conn.execute("INSERT OR IGNORE INTO rate_skips (user_id, kind, ref) VALUES (?,?,?)", (user_id, kind, ref))


def my_ratings(user_id: int) -> dict:
    """{"show:12": 5, "movie:603": 4, ...} for the signed-in person."""
    with db() as conn:
        return {f"{r['kind']}:{r['ref']}": int(r["stars"])
                for r in conn.execute("SELECT kind, ref, stars FROM ratings WHERE user_id = ?", (user_id,))}


def ratings_list(user_id: int) -> list:
    """This person's ratings: their own first-class ones plus imported ones (marked with source)."""
    from .ratings_import import SOURCES, effective
    with db() as conn:
        out = []
        for r in effective(conn, [user_id]):
            out.append(_item_view(conn, r["kind"], r["ref"], r["title"], r["year"], 0)
                       | {"stars": int(r["stars"]), "source": "" if r["source"] == "app" else SOURCES.get(r["source"], r["source"])})
        return out


def imported_ratings(user_id: int) -> dict:
    from .ratings_import import imported_map
    with db() as conn:
        return imported_map(conn, user_id)


def _show_ids(r) -> dict:
    def num(v):
        v = str(v or "").strip()
        return int(v) if v.isdigit() and int(v) > 0 else None
    return {"tvmaze_id": num(r["tvmaze_id"]), "tvdb_id": num(r["tvdb_id"]), "tmdb_id": num(r["tmdb_id"])}


def _item_view(conn, kind, ref, title, year, viewed_at) -> dict:
    item = {"kind": kind, "ref": str(ref), "title": title or "", "year": year, "viewed_at": int(viewed_at or 0),
            "poster": "", "tvmaze_id": None, "tvdb_id": None, "tmdb_id": None}
    if kind == "show":
        s = conn.execute("SELECT * FROM shows WHERE id = ?", (int(ref),)).fetchone()
        if s:
            item.update(_show_ids(s))
            item["title"], item["year"] = s["title"], s["year"]
            item["poster"] = f"/api/poster/{s['id']}" if (s["thumb"] or "") else ""
            item["watched_count"] = int(s["viewed_leaf_count"] or 0)
            item["leaf_count"] = int(s["leaf_count"] or 0)
            item["tvmaze_status"] = s["tvmaze_status"] or ""
    else:
        if str(ref).startswith("rk:"):
            m = conn.execute("SELECT * FROM movies_owned WHERE rating_key = ?", (str(ref)[3:],)).fetchone()
        else:
            m = conn.execute("SELECT * FROM movies_owned WHERE tmdb_id = ?", (int(ref),)).fetchone()
            item["tmdb_id"] = int(ref)
        if m:
            item["title"], item["year"] = m["title"], m["year"]
            item["tmdb_id"] = m["tmdb_id"] or item["tmdb_id"]
            item["poster"] = f"/api/movies/plexposter/{m['rating_key']}" if (m["thumb"] or "") else ""
            item["cert"] = C.plex_label(m["content_rating"]) if "content_rating" in m.keys() else ""
        if not item.get("cert") and item.get("tmdb_id"):
            item["cert"] = C.labels(conn, [item["tmdb_id"]]).get(int(item["tmdb_id"]), "")
    return item


def rate_list(user_id: int, limit: int = 60) -> dict:
    """Titles this person watched in Plex but hasn't rated (or skipped), newest first."""
    with db() as conn:
        u = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        account = (u["plex_account_id"] if u and "plex_account_id" in u.keys() else None) or None
        done = {(r["kind"], r["ref"]) for r in conn.execute("SELECT kind, ref FROM ratings WHERE user_id = ?", (user_id,))}
        done |= {(r["kind"], r["ref"]) for r in conn.execute("SELECT kind, ref FROM imported_ratings WHERE user_id = ?", (user_id,))}
        done |= {(r["kind"], r["ref"]) for r in conn.execute("SELECT kind, ref FROM rate_skips WHERE user_id = ?", (user_id,))}
        rows = []   # (kind, ref, title, year, viewed_at)
        if account:
            for w in conn.execute("SELECT * FROM plex_watch WHERE account_id = ? ORDER BY viewed_at DESC", (int(account),)):
                if w["kind"] == "show":
                    s = conn.execute("SELECT id, title, year FROM shows WHERE plex_rating_key = ?", (w["rating_key"],)).fetchone()
                    if s:
                        rows.append(("show", str(s["id"]), s["title"], s["year"], w["viewed_at"]))
                else:
                    m = conn.execute("SELECT rating_key, title, year, tmdb_id FROM movies_owned WHERE rating_key = ?",
                                     (w["rating_key"],)).fetchone()
                    if m:
                        ref = str(m["tmdb_id"]) if m["tmdb_id"] else "rk:" + m["rating_key"]
                        rows.append(("movie", ref, m["title"], m["year"], w["viewed_at"]))
        else:
            for s in conn.execute("SELECT id, title, year, last_viewed_at FROM shows WHERE in_plex = 1 AND last_viewed_at > 0"):
                rows.append(("show", str(s["id"]), s["title"], s["year"], s["last_viewed_at"]))
            for m in conn.execute("SELECT rating_key, title, year, tmdb_id, last_viewed_at FROM movies_owned WHERE last_viewed_at > 0"):
                ref = str(m["tmdb_id"]) if m["tmdb_id"] else "rk:" + m["rating_key"]
                rows.append(("movie", ref, m["title"], m["year"], m["last_viewed_at"]))
        rows.sort(key=lambda r: -int(r[4] or 0))
        seen, out = set(), []
        for kind, ref, title, year, ts in rows:
            if (kind, ref) in done or (kind, ref) in seen:
                continue
            seen.add((kind, ref))
            it = _item_view(conn, kind, ref, title, year, ts)
            if account:
                # Plex's watched counts belong to the token's (owner's) account, not this person.
                it.pop("watched_count", None)
            out.append(it)
            if len(out) >= limit:
                break
        return {"items": out, "source": "plex_user" if account else "owner", "total": len(out)}


# ---------------------------------------------------------------------------
# people
# ---------------------------------------------------------------------------
def people(viewer: dict) -> list:
    with db() as conn:
        if viewer.get("single"):
            return [{"id": viewer["id"], "name": "Me", "me": True}]
        rows = conn.execute("SELECT id, name, role FROM users WHERE role IN ('admin', 'member') ORDER BY id").fetchall()
        return [{"id": r["id"], "name": r["name"], "me": r["id"] == viewer["id"]} for r in rows]


def watch_links() -> list:
    with db() as conn:
        return [{"id": r["id"], "name": r["name"], "role": r["role"] or "", "plex_account_id": r["plex_account_id"]}
                for r in conn.execute("SELECT id, name, role, plex_account_id FROM users ORDER BY id")
                if (r["role"] in ("admin", "member")) or r["name"] == "Me"]


def set_watch_link(person_id: int, account_id) -> None:
    aid = None
    if account_id not in (None, "", 0, "0"):
        try:
            aid = int(account_id)
        except (TypeError, ValueError):
            raise ValueError("Pick a Plex user from the list.")
        if aid <= 0:
            raise ValueError("Pick a Plex user from the list.")
    with db() as conn:
        if not conn.execute("SELECT 1 FROM users WHERE id = ?", (int(person_id),)).fetchone():
            raise ValueError("That person was not found.")
        conn.execute("UPDATE users SET plex_account_id = ? WHERE id = ?", (aid, int(person_id)))


# ---------------------------------------------------------------------------
# recommendations (pure scoring, easy to test)
# ---------------------------------------------------------------------------
def _join(names: list) -> str:
    if len(names) <= 1:
        return "".join(names)
    return ", ".join(names[:-1]) + " and " + names[-1]


def score_candidates(members: list, seeds: list, negs: list, lists: dict, exclude: set,
                     viewer_id: int, names: dict, limit: int = MAX_RESULTS) -> list:
    """Combine everyone's liked titles into one ranked list.

    members: person ids watching together. seeds: [{"member", "kind", "tmdb_id", "stars", "title"}]
    (4-5 stars). negs: same shape for 1-2 stars. lists: {(kind, tmdb_id): [(item, source), ...]}
    where source is "recommendations" or "similar" and item is a TMDB result dict.
    exclude: {(kind, tmdb_id)} never shown (owned, rated, Don't care, tracked).
    """
    members = list(dict.fromkeys(int(m) for m in members))
    cand = {}
    for sd in seeds:
        if sd["member"] not in members:
            continue
        boost = 1.6 if int(sd["stars"]) >= 5 else 1.0
        pos_in = {}
        for item, source in lists.get((sd["kind"], sd["tmdb_id"]), []):
            k = (sd["kind"], int(item.get("id") or 0))
            if not k[1] or k in exclude or item.get("adult"):
                continue
            src_n = pos_in.setdefault(source, 0)
            pos_in[source] = src_n + 1
            w = boost * (1.0 if source == "recommendations" else 0.6) / (1 + src_n * 0.08)
            c = cand.setdefault(k, {"item": item, "kind": sd["kind"], "by_member": {}, "by_seed": {}, "neg": set()})
            c["by_member"][sd["member"]] = c["by_member"].get(sd["member"], 0.0) + w
            seed = c["by_seed"].setdefault((sd["kind"], sd["tmdb_id"]), {"title": re.sub(r"\s*\(\d{4}\)$", "", sd["title"] or ""), "members": {}, "w": 0.0})
            seed["members"][sd["member"]] = max(seed["members"].get(sd["member"], 0.0), w)
            seed["w"] += w
    for ng in negs:
        if ng["member"] not in members:
            continue
        for item, _source in lists.get((ng["kind"], ng["tmdb_id"]), []):
            k = (ng["kind"], int(item.get("id") or 0))
            if k in cand:
                cand[k]["neg"].add(ng["member"])
    out = []
    for k, c in cand.items():
        likers = [m for m in members if c["by_member"].get(m, 0) > 0]
        score = sum(c["by_member"].values()) * (1 + 0.6 * (len(likers) - 1))
        # Near something a person watching rated 1-2 stars: strong penalty, veto if
        # someone dislikes the neighbourhood and nobody else is excited about it.
        for m in c["neg"]:
            score *= 0.25 if m not in likers else 0.5
        if c["neg"] and len(likers) <= len(c["neg"] - set(likers)):
            continue
        if score < 0.2:
            continue
        out.append((score, k, c, likers))
    out.sort(key=lambda x: (-x[0], str(x[2]["item"].get("title") or x[2]["item"].get("name") or "")))
    res = []
    for score, k, c, likers in out[:limit]:
        res.append({"kind": k[0], "tmdb_id": k[1], "score": round(score, 3),
                    "reason": reason_text(c, likers, members, viewer_id, names), "item": c["item"],
                    "likers": likers, "warned": sorted(c["neg"])})
    return res


def reason_text(c: dict, likers: list, members: list, viewer_id: int, names: dict) -> str:
    def who(m):
        return "you" if m == viewer_id else names.get(m, "someone")
    # A title everyone watching liked, that led here? "Because you both liked Dig".
    if len(members) > 1 and len(likers) == len(members):
        shared = [s for s in c["by_seed"].values() if all(m in s["members"] for m in members)]
        if shared:
            best = max(shared, key=lambda s: s["w"])
            word = "both" if len(members) == 2 else "all"
            lead = "you " + word if viewer_id in members else _join([who(m) for m in members]) + (" both" if len(members) == 2 else " all")
            return f"Because {lead} liked {best['title']}"
    parts = []
    order = sorted(likers, key=lambda m: (m != viewer_id, -c["by_member"].get(m, 0)))
    for m in order:
        mine = [s for s in c["by_seed"].values() if m in s["members"]]
        if not mine:
            continue
        top = max(mine, key=lambda s: s["members"][m])
        parts.append(f"{who(m)} liked {top['title']}")
    return ("Because " + _join(parts)) if parts else "Popular with people who like what you watch"


# ---------------------------------------------------------------------------
# gathering data for recommendations
# ---------------------------------------------------------------------------
def _year(item) -> Optional[int]:
    d = item.get("first_air_date") or item.get("release_date") or ""
    return int(d[:4]) if len(d) >= 4 and d[:4].isdigit() else None


def _title(item) -> str:
    return item.get("name") or item.get("title") or ""


def owned_sets(conn) -> dict:
    """TMDB ids and normalised title|year keys already in Plex, tracked, or hidden."""
    hid = household_uid(conn)
    tv_ids, tv_titles, mv_ids, mv_titles = set(), set(), set(), set()
    for s in conn.execute(
        """SELECT s.title, s.year, s.tmdb_id, s.in_plex, p.track FROM shows s
           LEFT JOIN picks p ON p.show_id = s.id AND p.user_id = ?""", (hid,)):
        if not (s["in_plex"] or s["track"]):
            continue
        t = str(s["tmdb_id"] or "")
        if t.isdigit():
            tv_ids.add(int(t))
        tv_titles.add(f"{norm_title(s['title'])}|{s['year'] or ''}")
        tv_titles.add(norm_title(s["title"]) + "|")
    for m in conn.execute("SELECT title, year, tmdb_id FROM movies_owned"):
        if m["tmdb_id"]:
            mv_ids.add(int(m["tmdb_id"]))
        mv_titles.add(f"{norm_title(m['title'])}|{m['year'] or ''}")
    return {"tv_ids": tv_ids, "tv_titles": tv_titles, "mv_ids": mv_ids, "mv_titles": mv_titles}


def is_owned(sets: dict, kind: str, item: dict) -> bool:
    tid = int(item.get("id") or 0)
    key = f"{norm_title(_title(item))}|{_year(item) or ''}"
    if kind == "tv":
        return tid in sets["tv_ids"] or key in sets["tv_titles"]
    return tid in sets["mv_ids"] or key in sets["mv_titles"]


def hidden_sets(conn) -> set:
    """Anyone's Don't care, household Don't care shows, ignored or tracked movies, For You picks."""
    out = {(r["kind"], int(r["tmdb_id"])) for r in conn.execute("SELECT kind, tmdb_id FROM foryou_hide")}
    for r in conn.execute("SELECT s.tmdb_id FROM dontcare d JOIN shows s ON s.id = d.show_id"):
        t = str(r["tmdb_id"] or "")
        if t.isdigit():
            out.add(("tv", int(t)))
    for r in conn.execute("SELECT tmdb_id FROM movie_picks"):
        out.add(("movie", int(r["tmdb_id"])))
    for r in conn.execute("SELECT tmdb_id FROM foryou_movies"):
        out.add(("movie", int(r["tmdb_id"])))
    return out


def dontcare_titles(conn) -> set:
    return {norm_title(r["title"]) for r in conn.execute("SELECT title FROM dontcare") if r["title"]}


def _seed_tmdb(conn, api, r) -> Optional[int]:
    if r["kind"] == "movie":
        return int(r["ref"]) if str(r["ref"]).isdigit() else (int(r["tmdb_id"]) if r["tmdb_id"] else None)
    s = conn.execute("SELECT tmdb_id, tvdb_id FROM shows WHERE id = ?", (int(r["ref"]),)).fetchone()
    if not s:
        return None
    t = str(s["tmdb_id"] or "")
    if t.isdigit():
        return int(t)
    if api is None:
        return None
    try:
        found = api.find_tvdb(s["tvdb_id"])
    except Exception:
        found = None
    if found:
        conn.execute("UPDATE shows SET tmdb_id = ? WHERE id = ?", (str(found), int(r["ref"])))
    return found


def recommendations(cfg, viewer: dict, member_ids: list, kind: str = "", api=None, require_viewer: bool = True) -> dict:
    if not T.configured(cfg):
        return {"configured": False, "items": [], "people": people(viewer)}
    api = api or T.TMDB(cfg)
    ppl = people(viewer)
    valid = {p["id"] for p in ppl}
    members = [int(m) for m in member_ids if int(m) in valid] or [viewer["id"]]
    if require_viewer and viewer["id"] not in members:
        members.insert(0, viewer["id"])
    names = {p["id"]: p["name"] for p in ppl}
    with db() as conn:
        seeds, negs, rated_any = [], [], set()
        per_pos, per_neg = {}, {}
        from .ratings_import import effective
        for r in effective(conn, members):
            tkind = "tv" if r["kind"] == "show" else "movie"
            if kind and tkind != kind:
                continue
            tid = _seed_tmdb(conn, api, r)
            if not tid:
                continue
            rated_any.add((tkind, tid))
            rec = {"member": r["user_id"], "kind": tkind, "tmdb_id": tid, "stars": int(r["stars"]), "title": r["title"]}
            if r["stars"] >= 4 and per_pos.get(r["user_id"], 0) < MAX_SEEDS:
                per_pos[r["user_id"]] = per_pos.get(r["user_id"], 0) + 1
                seeds.append(rec)
            elif r["stars"] <= 2 and per_neg.get(r["user_id"], 0) < MAX_NEG:
                per_neg[r["user_id"]] = per_neg.get(r["user_id"], 0) + 1
                negs.append(rec)
        sets = owned_sets(conn)
        hidden = hidden_sets(conn)
        dc_titles = dontcare_titles(conn)
    # Similar titles too when anyone picked gave this title five stars (whatever order they come in).
    five_star = {(sd["kind"], sd["tmdb_id"]) for sd in seeds if sd["stars"] >= 5}
    lists, calls_before = {}, api.calls
    for sd in seeds + negs:
        key = (sd["kind"], sd["tmdb_id"])
        if key in lists:
            continue
        got = []
        try:
            got += [(x, "recommendations") for x in api.recs(sd["kind"], sd["tmdb_id"], "recommendations")]
            if key in five_star:
                got += [(x, "similar") for x in api.recs(sd["kind"], sd["tmdb_id"], "similar")]
        except T.TMDBAuthError:
            raise
        except Exception:
            pass
        lists[key] = got
    exclude = set(rated_any) | hidden
    for key, lst in lists.items():
        for item, _src in lst:
            k = (key[0], int(item.get("id") or 0))
            if is_owned(sets, key[0], item) or (key[0] == "tv" and norm_title(_title(item)) in dc_titles):
                exclude.add(k)
            if item.get("adult") or (item.get("vote_count") or 0) < 15:
                exclude.add(k)
    scored = score_candidates(members, seeds, negs, lists, exclude, viewer["id"], names)
    items = []
    with db() as conn:
        for s in scored:
            it = s["item"]
            conn.execute(
                "INSERT OR REPLACE INTO tmdb_meta (kind, tmdb_id, title, year, poster_path, release_date, genre_ids) VALUES (?,?,?,?,?,?,?)",
                (s["kind"], s["tmdb_id"], _title(it), _year(it), it.get("poster_path") or "",
                 it.get("first_air_date") or it.get("release_date") or "", json.dumps(it.get("genre_ids") or [])))
            items.append({
                "kind": s["kind"], "tmdb_id": s["tmdb_id"], "title": _title(it), "year": _year(it),
                "overview": (it.get("overview") or "")[:280], "vote": round(float(it.get("vote_average") or 0), 1),
                "poster": f"/api/foryou/poster/{s['kind']}/{s['tmdb_id']}" if it.get("poster_path") else "",
                "reason": s["reason"], "warned": [names.get(m, "") for m in s["warned"]],
                "genres": genre_names(cfg, s["kind"], it.get("genre_ids") or [], api),
            })
    mids = [i["tmdb_id"] for i in items if i["kind"] == "movie"]
    if mids:
        try:
            cm = C.lookup(api, mids, getattr(cfg, "tmdb_country", "US"), max_new=24)
        except Exception:
            cm = {}
        for i in items:
            if i["kind"] == "movie":
                i["cert"] = cm.get(i["tmdb_id"], "")
    return {"configured": True, "items": items, "people": ppl, "members": members,
            "seeds": len(seeds), "tmdb_calls": api.calls - calls_before}


_GENRES = {}


def genres(cfg, kind: str = "movie", api=None) -> list:
    kind = "tv" if kind == "tv" else "movie"
    if kind in _GENRES:
        return _GENRES[kind]
    if not T.configured(cfg):
        return []
    api = api or T.TMDB(cfg)
    try:
        data = api.get(f"/genre/{kind}/list", {"language": "en-US"}, f"genres-{kind}", 720) or {}
    except Exception:
        return []
    _GENRES[kind] = [{"id": int(g["id"]), "name": g["name"]} for g in data.get("genres") or [] if g.get("id")]
    return _GENRES[kind]


def genre_names(cfg, kind, ids, api=None) -> list:
    m = {g["id"]: g["name"] for g in genres(cfg, kind, api)}
    return [m[i] for i in ids if i in m][:3]


# ---------------------------------------------------------------------------
# actions: Track / Don't care
# ---------------------------------------------------------------------------
def hide(user_id: int, kind: str, tmdb_id: int, title: str = "", undo: bool = False) -> None:
    kind = "tv" if kind == "tv" else "movie"
    with db() as conn:
        if undo:
            conn.execute("DELETE FROM foryou_hide WHERE user_id=? AND kind=? AND tmdb_id=?", (user_id, kind, int(tmdb_id)))
        else:
            conn.execute("INSERT OR REPLACE INTO foryou_hide (user_id, kind, tmdb_id, title, created_at) VALUES (?,?,?,?,?)",
                         (user_id, kind, int(tmdb_id), str(title or "")[:200], time.time()))


def _meta(conn, kind, tmdb_id):
    return conn.execute("SELECT * FROM tmdb_meta WHERE kind=? AND tmdb_id=?", (kind, int(tmdb_id))).fetchone()


def track(cfg, tv, user: dict, kind: str, tmdb_id: int) -> dict:
    """Admin: Track it. Member: send a request (tracked right away if auto-track is on)."""
    from . import family as F
    from . import movies as M
    from . import refresh as R
    tmdb_id = int(tmdb_id)
    with db() as conn:
        meta = _meta(conn, kind, tmdb_id)
    if not meta:
        raise ValueError("Reload For You and try again.")
    admin = user.get("role") == "admin"
    if kind == "tv":
        if not T.configured(cfg):
            # TMDB is turned off: don't contact it (Privacy lists it as inactive).
            raise ValueError("TMDB is turned off in Settings, so this show can’t be looked up. Add it from Shows instead.")
        api = T.TMDB(cfg)
        ext = api.tv_external_ids(tmdb_id) or {}
        data = tv.lookup(ext.get("imdb_id"), ext.get("tvdb_id")) if tv else None
        if not data or not data.get("id"):
            raise ValueError(f"TVmaze doesn’t list “{meta['title']}” yet, so it can’t be tracked.")
        if admin:
            show_id = R.add_tvmaze_show(cfg, tv, int(data["id"]), user["id"], track=True)
            with db() as conn:
                conn.execute("UPDATE shows SET tmdb_id = ? WHERE id = ? AND COALESCE(tmdb_id, '') = ''", (str(tmdb_id), show_id))
            return {"ok": True, "state": "tracked", "show_id": show_id}
        req = F.create_request(user["id"], int(data["id"]), "From For You", tv, cfg=cfg,
                               auto=bool(getattr(cfg, "auto_track_requests", True)))
        return {"ok": True, "state": req.get("status") or "pending"}
    # movie
    with db() as conn:
        if conn.execute("SELECT 1 FROM movies_owned WHERE tmdb_id = ?", (tmdb_id,)).fetchone():
            raise ValueError("That movie is already in Plex.")
        conn.execute("INSERT OR IGNORE INTO foryou_movies (tmdb_id, title, year, release_date, added_by, added_at) VALUES (?,?,?,?,?,?)",
                     (tmdb_id, meta["title"], meta["year"], meta["release_date"] or "", user.get("name", ""), date.today().isoformat()))
        if admin:
            M._set_pick_conn(conn, tmdb_id, "track", meta["title"], meta["year"], user.get("name", ""))
            return {"ok": True, "state": "tracked"}
    req = M.create_request(user, tmdb_id, "From For You", auto=bool(getattr(cfg, "auto_track_requests", True)))
    return {"ok": True, "state": req.get("status") or "pending"}


# ---------------------------------------------------------------------------
# Movies → Discover
# ---------------------------------------------------------------------------
RTYPES = {"theatrical": "2|3", "streaming": "4", "tv": "6"}
SORTS = {"popularity": "popularity.desc", "rating": "vote_average.desc", "release": "primary_release_date.desc"}


def discover_params(q: dict, country: str = "US", today: Optional[date] = None) -> dict:
    """Turn the page's filters into TMDB /discover/movie params (validated)."""
    today = today or date.today()

    def year(v):
        v = str(v or "").strip()
        return int(v) if v.isdigit() and 1900 <= int(v) <= today.year + 3 else None
    yf, yt = year(q.get("year_from")), year(q.get("year_to"))
    if yf and yt and yf > yt:
        yf, yt = yt, yf
    p = {"include_adult": "false", "include_video": "false", "language": "en-US",
         "sort_by": SORTS.get(str(q.get("sort") or ""), "popularity.desc")}
    if yf:
        p["primary_release_date.gte"] = f"{yf}-01-01"
    if yt:
        p["primary_release_date.lte"] = f"{yt}-12-31"
    if p["sort_by"] == "primary_release_date.desc" and "primary_release_date.lte" not in p:
        p["primary_release_date.lte"] = today.isoformat()   # newest released first, not far-future placeholders
    g = str(q.get("genre") or "").strip()
    if g.isdigit():
        p["with_genres"] = g
    rt = str(q.get("rtype") or "")
    if rt in RTYPES:
        p["with_release_type"] = RTYPES[rt]
        p["region"] = (country or "US").upper()[:2]
    cert = str(q.get("cert") or "").strip()
    if cert in C.FILTERS:
        p["certification_country"] = "US"
        p.update(C.FILTERS[cert])
    mv = str(q.get("min_votes") or "").strip()
    if mv.isdigit() and int(mv) > 0:
        p["vote_count.gte"] = str(min(int(mv), 100000))
    elif p["sort_by"] == "vote_average.desc":
        p["vote_count.gte"] = "200"     # otherwise "top rated" is full of 10/10 films with 3 votes
    page = str(q.get("page") or "1")
    p["page"] = str(min(max(int(page) if page.isdigit() else 1, 1), 500))
    return p


def discover(cfg, q: dict, api=None) -> dict:
    if not T.configured(cfg):
        return {"configured": False, "results": [], "genres": []}
    api = api or T.TMDB(cfg)
    params = discover_params(q, getattr(cfg, "tmdb_country", "US"))
    key = hashlib.sha1(json.dumps(params, sort_keys=True).encode()).hexdigest()[:16]
    data = api.get("/discover/movie", params, f"discover-{key}", 24) or {}
    show_owned = str(q.get("show_owned") or "") in ("1", "true", "yes")
    gmap = {g["id"]: g["name"] for g in genres(cfg, "movie", api)}
    out = []
    with db() as conn:
        sets = owned_sets(conn)
        hidden = hidden_sets(conn)
        hide_ids = {t for (k, t) in hidden if k == "movie"}
        tracked = {r["tmdb_id"] for r in conn.execute("SELECT tmdb_id FROM movie_picks WHERE state='track'")}
        for it in data.get("results") or []:
            tid = int(it.get("id") or 0)
            if not tid or it.get("adult"):
                continue
            owned = is_owned(sets, "movie", it)
            dontcare = conn.execute("SELECT 1 FROM foryou_hide WHERE kind='movie' AND tmdb_id=?", (tid,)).fetchone() is not None
            ignored = conn.execute("SELECT 1 FROM movie_picks WHERE tmdb_id=? AND state='ignore'", (tid,)).fetchone() is not None
            if dontcare or ignored:
                continue
            if owned and not show_owned:
                continue
            conn.execute(
                "INSERT OR REPLACE INTO tmdb_meta (kind, tmdb_id, title, year, poster_path, release_date, genre_ids) VALUES (?,?,?,?,?,?,?)",
                ("movie", tid, _title(it), _year(it), it.get("poster_path") or "", it.get("release_date") or "",
                 json.dumps(it.get("genre_ids") or [])))
            out.append({
                "tmdb_id": tid, "title": _title(it), "year": _year(it), "release_date": it.get("release_date") or "",
                "genres": [gmap[g] for g in it.get("genre_ids") or [] if g in gmap][:3],
                "vote": round(float(it.get("vote_average") or 0), 1), "votes": int(it.get("vote_count") or 0),
                "overview": (it.get("overview") or "")[:240],
                "poster": f"/api/foryou/poster/movie/{tid}" if it.get("poster_path") else "",
                "in_plex": owned, "tracked": tid in tracked,
            })
    if out:
        try:
            cm = C.lookup(api, [m["tmdb_id"] for m in out], getattr(cfg, "tmdb_country", "US"), max_new=len(out))
        except Exception:
            cm = {}
        for m in out:
            m["cert"] = cm.get(m["tmdb_id"], "")
        fk = str(q.get("cert") or "")
        if fk in C.ALLOWED and (getattr(cfg, "tmdb_country", "US") or "US").upper() == "US":
            out = [m for m in out if C.allowed(fk, m["cert"])]
    return {"configured": True, "results": out, "page": int(data.get("page") or 1),
            "total_pages": min(int(data.get("total_pages") or 1), 500), "genres": genres(cfg, "movie", api),
            "rtype": str(q.get("rtype") or ""), "cert": str(q.get("cert") or "")}


def poster_path(kind: str, tmdb_id: int) -> str:
    with db() as conn:
        r = conn.execute("SELECT poster_path FROM tmdb_meta WHERE kind=? AND tmdb_id=?",
                         ("tv" if kind == "tv" else "movie", int(tmdb_id))).fetchone()
        return (r["poster_path"] or "") if r else ""
