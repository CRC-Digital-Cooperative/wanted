"""What to watch: pick who's watching, get something from the library you already own.

Ranking uses the same combined-rating and veto rules as For You
(foryou.score_candidates), restricted to owned titles nobody picked has
finished, plus direct endorsements: a title one person rated 4–5 stars that
the others haven't seen. Anyone picked who rated a title 1–2 stars vetoes it.
Optionally adds a "Not in your library" section of TMDB picks (the For You list).
Ratings are Wanted's own plus imported Plex/Jellyfin ones (Wanted's win).
"""
from __future__ import annotations

import time
from typing import Optional

from . import certs as C
from . import foryou as FY
from . import tmdb as T
from . import streaming as ST
from . import watchprog as WP
from .db import db, household_uid
from .ratings_import import SOURCES, effective
from .util import norm_title

MAX_OWNED = 30
FALLBACK = 12


def _who(m, viewer_id, names):
    return "you" if m == viewer_id else names.get(m, "someone")


def owned_index(conn) -> dict:
    """Owned shows/movies by TMDB id and by title|year, with the local ref used for ratings/posters."""
    idx = {"tv": {}, "movie": {}, "tv_t": {}, "movie_t": {}, "items": {}}
    for s in conn.execute("SELECT id, title, year, tmdb_id, thumb, leaf_count, viewed_leaf_count, added_at, tvmaze_id, tvdb_id,"
                          " genres FROM shows WHERE in_plex = 1"):
        key = ("show", str(s["id"]))
        rec = {"kind": "show", "ref": str(s["id"]), "title": s["title"], "year": s["year"], "thumb": s["thumb"] or "",
               "leaf": int(s["leaf_count"] or 0), "viewed": int(s["viewed_leaf_count"] or 0), "added_at": int(s["added_at"] or 0),
               "tmdb_id": int(s["tmdb_id"]) if str(s["tmdb_id"] or "").isdigit() else None,
               "tvmaze_id": s["tvmaze_id"], "tvdb_id": s["tvdb_id"], "cert": "", "genres": WP.genres_of(s["genres"])}
        idx["items"][key] = rec
        if rec["tmdb_id"]:
            idx["tv"][rec["tmdb_id"]] = key
        idx["tv_t"].setdefault(f"{norm_title(s['title'])}|{s['year'] or ''}", key)
    for m in conn.execute("SELECT rating_key, title, year, tmdb_id, thumb, view_count, added_at, content_rating, duration, genres"
                          " FROM movies_owned"):
        ref = str(int(m["tmdb_id"])) if m["tmdb_id"] else "rk:" + m["rating_key"]
        key = ("movie", ref)
        rec = {"kind": "movie", "ref": ref, "rating_key": m["rating_key"], "title": m["title"], "year": m["year"],
               "thumb": m["thumb"] or "", "views": int(m["view_count"] or 0), "added_at": int(m["added_at"] or 0),
               "tmdb_id": int(m["tmdb_id"]) if m["tmdb_id"] else None, "cert": C.plex_label(m["content_rating"] or ""),
               "minutes": round(m["duration"] / 60) if m["duration"] else None, "genres": WP.genres_of(m["genres"])}
        idx["items"][key] = rec
        if rec["tmdb_id"]:
            idx["movie"][rec["tmdb_id"]] = key
        idx["movie_t"].setdefault(f"{norm_title(m['title'])}|{m['year'] or ''}", key)
    return idx


def lookup_owned(idx: dict, tkind: str, item: dict):
    tid = int(item.get("id") or 0)
    k = "tv" if tkind == "tv" else "movie"
    if tid in idx[k]:
        return idx[k][tid]
    return idx[k + "_t"].get(f"{norm_title(FY._title(item))}|{FY._year(item) or ''}")


def seen_by(conn, members: list, idx: dict) -> tuple:
    """({member: {keys finished}}, {member: {show keys started}}) from linked watch history, else household status."""
    finished, started = {}, {}
    accounts = {r["id"]: r["plex_account_id"] for r in conn.execute(
        f"SELECT id, plex_account_id FROM users WHERE id IN ({','.join('?' * len(members))})", members)}
    show_by_rk = {r["plex_rating_key"]: str(r["id"]) for r in conn.execute("SELECT id, plex_rating_key FROM shows WHERE plex_rating_key IS NOT NULL")}
    for m in members:
        f, st = set(), set()
        aid = accounts.get(m)
        if aid:
            for w in conn.execute("SELECT kind, rating_key FROM plex_watch WHERE account_id = ?", (int(aid),)):
                if w["kind"] == "movie":
                    r = conn.execute("SELECT tmdb_id FROM movies_owned WHERE rating_key = ?", (w["rating_key"],)).fetchone()
                    if r:
                        f.add(("movie", str(int(r["tmdb_id"])) if r["tmdb_id"] else "rk:" + w["rating_key"]))
                elif w["rating_key"] in show_by_rk:
                    st.add(("show", show_by_rk[w["rating_key"]]))
        else:
            for key, rec in idx["items"].items():
                if rec["kind"] == "movie" and rec["views"] > 0:
                    f.add(key)
                elif rec["kind"] == "show" and rec["viewed"] > 0:
                    (f if rec["leaf"] and rec["viewed"] >= rec["leaf"] else st).add(key)
        finished[m], started[m] = f, st
    return finished, started


def rank_owned(members: list, viewer_id: int, names: dict, idx: dict, ratings: list, finished: dict, started: dict,
               scored: list, limit: int = MAX_OWNED) -> list:
    """Pure ranking (easy to test).

    ratings: effective rating rows for the members. scored: foryou.score_candidates output already
    limited to owned titles, each with "key" = owned key. Returns [{key, score, reason, warned, likers, source}].
    """
    by_key = {}
    for r in ratings:
        by_key.setdefault((r["kind"], str(r["ref"])), {})[r["user_id"]] = r
    out = {}
    # 1) Direct endorsements: someone picked loved it, the others haven't seen it.
    for key, who in by_key.items():
        if key not in idx["items"]:
            continue
        lovers = [m for m in members if m in who and int(who[m]["stars"]) >= 4]
        haters = [m for m in members if m in who and int(who[m]["stars"]) <= 2]
        if haters or not lovers:
            continue
        fresh = [m for m in members if m not in who and key not in finished.get(m, set())]
        if not fresh:
            continue                      # everyone picked has seen/rated it
        score = sum(2.0 if int(who[m]["stars"]) >= 5 else 1.2 for m in lovers) * (1 + 0.3 * (len(fresh) - 1))
        best = max(lovers, key=lambda m: int(who[m]["stars"]))
        src = who[best].get("source", "app")
        stars = int(who[best]["stars"])
        lead = _who(best, viewer_id, names)
        lead = lead[:1].upper() + lead[1:]
        fresh_names = [_who(m, viewer_id, names) for m in fresh]
        tail = (" — new for " + FY._join(fresh_names)) if len(members) > 1 else ""
        out[key] = {"key": key, "score": score, "likers": lovers, "warned": [],
                    "reason": f"{lead} rated it {stars}★" + (f" in {SOURCES.get(src, src)}" if src in SOURCES else "") + tail,
                    "source": "endorsed"}
    # 2) Owned titles TMDB links to things the group liked (For You scoring + veto).
    vetoed = {k for k, who in by_key.items() if any(m in who and int(who[m]["stars"]) <= 2 for m in members)}
    for s in scored:
        key = s["key"]
        if key in vetoed or key in out:
            continue
        if all(key in finished.get(m, set()) or (key in by_key and m in by_key[key]) for m in members):
            continue
        out[key] = {"key": key, "score": s["score"], "likers": s["likers"], "warned": s["warned"],
                    "reason": s["reason"], "source": "similar"}
    for key, o in out.items():
        st = [m for m in members if key in started.get(m, set())]
        if st:
            o["started"] = [_who(m, viewer_id, names) for m in st]
    return sorted(out.values(), key=lambda o: (-o["score"], idx["items"][o["key"]]["title"]))[:limit]


def fallback_owned(members, idx, ratings, finished, exclude: set, limit=FALLBACK) -> list:
    """Unwatched owned titles nobody picked has rated, newest additions first."""
    rated = {(r["kind"], str(r["ref"])) for r in ratings}
    keys = [k for k, rec in idx["items"].items()
            if k not in exclude and k not in rated and not any(k in finished.get(m, set()) for m in members)]
    keys.sort(key=lambda k: -idx["items"][k]["added_at"])
    return [{"key": k, "score": 0, "likers": [], "warned": [], "reason": "Not watched yet", "source": "unwatched"} for k in keys[:limit]]


def _view(rec: dict, o: dict, names: dict, meta: Optional[dict] = None) -> dict:
    meta = meta or {}
    poster = ""
    if rec["thumb"]:
        poster = f"/api/poster/{rec['ref']}" if rec["kind"] == "show" else f"/api/movies/plexposter/{rec['rating_key']}"
    return {
        "kind": rec["kind"], "ref": rec["ref"], "tmdb_id": rec.get("tmdb_id"), "title": rec["title"], "year": rec["year"],
        "tvmaze_id": rec.get("tvmaze_id"), "tvdb_id": rec.get("tvdb_id"),
        "poster": poster, "cert": rec.get("cert") or "", "reason": o["reason"], "source": o["source"],
        "warned": [names.get(m, "") for m in o.get("warned", [])], "started": o.get("started", []),
        "overview": (meta.get("overview") or "")[:280], "vote": round(float(meta.get("vote_average") or 0), 1) or None,
        "genres": rec.get("genres") or meta.get("genres") or [],
        "minutes": rec.get("minutes"), "fit": _fit_view(o.get("fit")), "show_id": int(rec["ref"]) if rec["kind"] == "show" else None,
    }


def _fit_view(fit) -> Optional[dict]:
    if not fit:
        return None
    n, m = len(fit), WP.total_minutes(fit)
    return {"count": n, "minutes": m, "range": WP.range_label(fit),
            "label": f"{n} episode{'s' if n != 1 else ''}, {WP.fmt_minutes(m)}",
            "estimated": any(e.get("estimated") for e in fit)}


def what_to_watch(cfg, viewer: dict, member_ids: list, kind: str = "", outside: bool = False, api=None,
                  minutes: str = "", mood: str = "", now: Optional[float] = None, streaming: bool = False) -> dict:
    """Everything the What to watch screen shows for the people picked.

    minutes: "" | "30" | "60" | "120" | "180" (3 hr+). mood: "" or a key of watchprog.MOODS.
    """
    now = time.time() if now is None else now
    ppl = FY.people(viewer)
    valid = {p["id"] for p in ppl}
    members = [int(m) for m in dict.fromkeys(member_ids) if int(m) in valid] or [viewer["id"]]
    names = {p["id"]: p["name"] for p in ppl}
    configured = T.configured(cfg)
    budget, open_ended = WP.parse_budget(minutes)
    mood = mood if mood in WP.MOODS else ""
    days = int(getattr(cfg, "unfinished_days", 14) or 14)
    with db() as conn:
        idx = owned_index(conn)
        ratings = effective(conn, members)
        finished, started = seen_by(conn, members, idx)
        ep_map = WP.show_episodes(conn)
        prog = WP.member_progress(conn, members, ep_map)
        WP.record_bumps(conn, members, days, now, ep_map, prog)
        bstats = WP.bump_stats(conn)
        dropped = WP.dropped_shows(conn, members)
        snz = WP.snoozed(conn, members, now)
        meta = WP.show_meta(conn)
        titles = {k: v["title"] for k, v in meta.items()}
        still = WP.unfinished(conn, members, days, now, ep_map, prog, titles)
        nxt = WP.next_up(conn, members, ep_map, prog, budget, open_ended,
                         exclude=dropped | {u["show_id"] for u in still})
        bumped = WP.bumped_list(conn, members, names)
        drop_tmdb = [int(v["tmdb_id"]) for k, v in meta.items() if k in dropped and str(v["tmdb_id"] or "").isdigit()]
        mine = _my_unstarted(conn, members, kind)
    still_titles = {(u["title"] or "").strip().lower() for u in still}
    nxt = [n for n in nxt if (n["title"] or "").strip().lower() not in still_titles]
    if mood:
        nxt = [n for n in nxt if WP.mood_match(mood, n["genres"], kind="show")]
    if kind in ("tv", "movie"):
        want = "show" if kind == "tv" else "movie"
        idx["items"] = {k: v for k, v in idx["items"].items() if k[0] == want}
        if kind == "movie":
            nxt, still, bumped = [], [], []   # show-only sections stay hidden under Movies
    scored, metas, seeds_n = [], {}, 0
    if configured:
        api = api or T.TMDB(cfg)
        seeds, negs = [], []
        per_pos, per_neg = {}, {}
        with db() as conn:
            for r in ratings:
                tkind = "tv" if r["kind"] == "show" else "movie"
                if kind and tkind != kind:
                    continue
                tid = FY._seed_tmdb(conn, api, r)
                if not tid:
                    continue
                rec = {"member": r["user_id"], "kind": tkind, "tmdb_id": tid, "stars": int(r["stars"]), "title": r["title"]}
                if r["stars"] >= 4 and per_pos.get(r["user_id"], 0) < FY.MAX_SEEDS:
                    per_pos[r["user_id"]] = per_pos.get(r["user_id"], 0) + 1
                    seeds.append(rec)
                elif r["stars"] <= 2 and per_neg.get(r["user_id"], 0) < FY.MAX_NEG:
                    per_neg[r["user_id"]] = per_neg.get(r["user_id"], 0) + 1
                    negs.append(rec)
        seeds_n = len(seeds)
        lists = {}
        # "Dropped it" is a mild negative: titles TMDB links to a dropped show score a little lower.
        drops = [{"kind": "tv", "tmdb_id": t, "stars": 3} for t in drop_tmdb[:5] if kind != "movie"]
        # Similar titles too when anyone picked gave this title five stars (whatever order they come in).
        five_star = {(sd["kind"], sd["tmdb_id"]) for sd in seeds if sd["stars"] >= 5}
        for sd in seeds + negs + drops:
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
        drop_near = {("tv", int(x.get("id") or 0)) for d in drops for x, _s in lists.get((d["kind"], d["tmdb_id"]), [])}
        exclude, owned_of = set(), {}
        for lk, lst in lists.items():
            for item, _src in lst:
                k = (lk[0], int(item.get("id") or 0))
                ok = lookup_owned(idx, lk[0], item)
                if not ok or ok not in idx["items"]:
                    exclude.add(k)
                else:
                    owned_of[k] = ok
                    metas.setdefault(ok, {"overview": item.get("overview"), "vote_average": item.get("vote_average"),
                                          "genres": FY.genre_names(cfg, lk[0], item.get("genre_ids") or [], api)})
        for s in FY.score_candidates(members, seeds, negs, lists, exclude, viewer["id"], names, limit=400):
            ok = owned_of.get((s["kind"], s["tmdb_id"]))
            if ok:
                if (s["kind"], s["tmdb_id"]) in drop_near:
                    s = dict(s, score=s["score"] * 0.8)
                scored.append(dict(s, key=ok))
    ranked = rank_owned(members, viewer["id"], names, idx, ratings, finished, started, scored, limit=400)
    ranked += fallback_owned(members, idx, ratings, finished, {o["key"] for o in ranked}, limit=400)
    skip_shows = dropped | {n["show_id"] for n in nxt} | {u["show_id"] for u in still}
    picked = []
    for o in ranked:
        key = o["key"]
        rec = idx["items"][key]
        if key in snz:
            continue
        if mood and not WP.mood_match(mood, rec.get("genres") or (metas.get(key) or {}).get("genres") or [], kind=rec["kind"]):
            continue
        if rec["kind"] == "show":
            sid = int(rec["ref"])
            if sid in skip_shows:
                continue
            eps = ep_map.get(sid) or []
            fit = WP.fit_episodes(eps, WP.group_next(eps, prog, members, sid), budget, open_ended) if eps else None
            if not fit and (eps or budget):
                continue
            o = dict(o, fit=fit, score=o["score"] * WP.bump_factor(bstats, sid))
        else:
            if not WP.movie_fits(rec.get("minutes"), budget, open_ended):
                continue
            o = dict(o, fit=None)
        picked.append(o)
    top = sorted([o for o in picked if o["source"] != "unwatched"], key=lambda o: -o["score"])
    rest = [o for o in picked if o["source"] == "unwatched"][:FALLBACK] if len(top) < 6 else []
    ranked = (top + rest)[:MAX_OWNED]
    where = "In " + ("Jellyfin" if getattr(cfg, "media_backend", "plex") == "jellyfin" else "Plex")
    items = [dict(_view(idx["items"][o["key"]], o, names, metas.get(o["key"])), where=where) for o in ranked]
    out = {"people": ppl, "members": members, "configured": configured, "items": items, "seeds": seeds_n,
           "outside": [], "outside_on": bool(outside), "minutes": minutes if budget else "", "mood": mood,
           "next_up": nxt, "still_watching": still[:3], "still_more": max(0, len(still) - 3), "bumped": bumped, "unfinished_days": days,
           "moods": [{"key": k, "label": v} for k, v in WP.MOOD_LABELS.items()]}
    st_on = bool(streaming) and ST.enabled(cfg)
    out["streaming_on"] = st_on
    out["streaming_available"] = ST.enabled(cfg)
    rec_items = None
    if (outside or st_on) and configured:
        try:
            rec_items = FY.recommendations(cfg, viewer, members, kind, api=api, require_viewer=False).get("items", [])
        except T.TMDBAuthError:
            raise
        except Exception:
            rec_items = []
        rec_items = [i for i in rec_items if not mood or WP.mood_match(mood, i.get("genres") or [], kind=i["kind"])]
        rec_items = [i for i in rec_items if (i["kind"] if i["kind"] == "movie" else "show", f"tmdb:{i['tmdb_id']}") not in snz]
    if st_on:
        api = api or (T.TMDB(cfg) if configured else None)
        extra = _my_items(cfg, api, mine, budget, open_ended, mood, snz)
        stream = _streaming_items(cfg, api, rec_items or [], kind, budget, open_ended, mood, snz, mine) if api else []
        items = _mix(items, extra + stream)
        out["items"] = items
    if outside and rec_items is not None:
        tv = lambda k: "tv" if k in ("tv", "show") else k   # streaming picks say "show", TMDB items "tv"
        shown = {(tv(i["kind"]), i.get("tmdb_id")) for i in out["items"] if i.get("streaming")}
        out["outside"] = [i for i in rec_items if (tv(i["kind"]), i["tmdb_id"]) not in shown][:18]
    return out


def _mix(owned: list, other: list, limit: int = MAX_OWNED + 12) -> list:
    """Two library picks, then one streaming pick, and so on (the library copy always wins a tie)."""
    out, a, b = [], list(owned), list(other)
    while (a or b) and len(out) < limit:
        for _ in range(2):
            if a:
                out.append(a.pop(0))
        if b:
            out.append(b.pop(0))
    return out


def _my_unstarted(conn, members: list, kind: str) -> list:
    """My shows/movies nobody picked has started (in-progress ones are in Next up)."""
    if kind == "movie":
        want = ("movie",)
    elif kind == "tv":
        want = ("show",)
    else:
        want = ("show", "movie")
    seen = {(r["my_id"]) for r in conn.execute(
        f"SELECT DISTINCT my_id FROM my_watched WHERE user_id IN ({','.join('?' * len(members))})", members)} if members else set()
    return [dict(r) for r in conn.execute("SELECT * FROM my_titles ORDER BY added_at DESC")
            if r["kind"] in want and r["id"] not in seen]


def _runtime(api, kind: str, tmdb_id: int) -> Optional[int]:
    try:
        if kind == "movie":
            return (api.movie(int(tmdb_id)) or {}).get("runtime") or None
        d = api.get(f"/tv/{int(tmdb_id)}", None, f"tv-detail-{int(tmdb_id)}", 168) or {}
        return ((d.get("episode_run_time") or [None])[0]) or (d.get("last_episode_to_air") or {}).get("runtime") or None
    except Exception:
        return None


def _stream_fit(kind: str, rt: Optional[int], budget, open_ended):
    """(ok, fit dict or None) for a title nobody has started: a movie must fit; a show starts at S1E1."""
    if kind == "movie":
        return WP.movie_fits(rt, budget, open_ended), None
    guessed = not rt
    rt = rt or 45
    if budget is None:
        n = 1
    else:
        cap = max(budget, WP.OPEN_EPISODE_CAP) if open_ended else budget + WP.SLACK_MIN
        n = int(cap // rt)
        if n < 1:
            return False, None
    m = n * rt
    return True, {"count": n, "minutes": m, "range": "S1E1" + (f"–E{n}" if n > 1 else ""),
                  "label": f"{n} episode{'s' if n != 1 else ''}, {WP.fmt_minutes(m)}", "estimated": guessed}


def _my_items(cfg, api, mine: list, budget, open_ended, mood: str, snz: set) -> list:
    out = []
    for t in mine:
        k = t["kind"]
        if (k, f"my:{t['id']}") in snz:
            continue
        g = WP.genres_of(t["genres"])
        if mood and not WP.mood_match(mood, g, kind=k):
            continue
        ok, fit = _stream_fit(k, t["runtime"], budget, open_ended)
        if not ok:
            continue
        tk = "tv" if k == "show" else "movie"
        svc = ST.mine(cfg, ST.providers(cfg, api, tk, t["tmdb_id"], cached_only=True)) if (api and t["tmdb_id"]) else []
        out.append({"kind": k, "ref": f"my:{t['id']}", "my_id": t["id"], "show_id": -t["id"] if k == "show" else None,
                    "tmdb_id": t["tmdb_id"], "tvmaze_id": t["tvmaze_id"], "tvdb_id": None, "title": t["title"], "year": t["year"],
                    "poster": f"/api/foryou/poster/{tk}/{t['tmdb_id']}" if t["tmdb_id"] and t["poster_path"] else "",
                    "cert": "", "reason": "On your list", "source": "mine", "warned": [], "started": [], "overview": "",
                    "vote": None, "genres": g, "minutes": t["runtime"] if k == "movie" else None, "fit": fit,
                    "where": ST.on_label(svc) or (f"On {t['network']}" if t["network"] else "On your list"),
                    "streaming": True, "services": svc})
    return out[:6]


def _streaming_items(cfg, api, recs: list, kind: str, budget, open_ended, mood: str, snz: set, mine: list,
                     lookups: int = 30) -> list:
    """Recommended titles (not in the library) that stream on the ticked services, plus popular ones there."""
    from .db import db as _db
    with _db() as conn:
        have = {(("movie" if r["kind"] == "movie" else "tv"), r["tmdb_id"]) for r in conn.execute(
            "SELECT kind, tmdb_id FROM my_titles WHERE tmdb_id IS NOT NULL")}
    cands = [(i["kind"], i["tmdb_id"], i) for i in recs]
    if len(cands) < 12:
        kinds = [kind] if kind in ("tv", "movie") else ["tv", "movie"]
        gids = None
        if mood:
            gids = set().union(*(WP.MOODS[mood][k] for k in kinds))
        pop = []
        for k in kinds:
            res = ST.discover(cfg, api, k, gids if (gids and len(kinds) == 1) else None)
            pop += [(k, int(r["id"]), r) for r in res[:20] if r.get("id")]
        from .db import db as _db
        with _db() as conn:
            for k, tid, r in pop:
                ST.remember(conn, k, r)
        seen_c = {(k, t) for k, t, _ in cands}
        for k, tid, r in pop:
            if (k, tid) in seen_c:
                continue
            if mood and not WP.mood_match(mood, (), r.get("genre_ids") or [], kind=k):
                continue
            seen_c.add((k, tid))
            cands.append((k, tid, {"kind": k, "tmdb_id": tid, "title": r.get("title") or r.get("name") or "",
                                   "year": int((r.get("release_date") or r.get("first_air_date") or "0000")[:4] or 0) or None,
                                   "overview": (r.get("overview") or "")[:280], "vote": round(float(r.get("vote_average") or 0), 1),
                                   "poster": f"/api/foryou/poster/{k}/{tid}" if r.get("poster_path") else "",
                                   "reason": "Popular on your services", "warned": [], "genres": [], "cert": ""}))
    owned = _owned_tmdb()
    out = []
    for k, tid, it in cands[:lookups]:
        if (k, tid) in have or (k, tid) in owned:
            continue          # the library copy (or My shows) wins
        if ("movie" if k == "movie" else "show", f"tmdb:{tid}") in snz:
            continue
        svc = ST.mine(cfg, ST.providers(cfg, api, k, tid))
        if not svc:
            continue
        rt = _runtime(api, k, tid)
        ok, fit = _stream_fit("movie" if k == "movie" else "show", rt, budget, open_ended)
        if not ok:
            continue
        out.append({"kind": "movie" if k == "movie" else "show", "ref": f"tmdb:{tid}", "tmdb_id": tid, "tvmaze_id": None,
                    "tvdb_id": None, "title": it["title"], "year": it.get("year"), "poster": it.get("poster") or "",
                    "cert": it.get("cert") or "", "reason": it.get("reason") or "", "source": "streaming",
                    "warned": it.get("warned") or [], "started": [], "overview": it.get("overview") or "",
                    "vote": it.get("vote") or None, "genres": it.get("genres") or [], "minutes": rt if k == "movie" else None,
                    "fit": fit, "where": ST.on_label(svc), "streaming": True, "services": svc, "show_id": None})
        if len(out) >= 12:
            break
    return out


def _owned_tmdb() -> set:
    from .db import db as _db
    with _db() as conn:
        s = {("tv", int(r["tmdb_id"])) for r in conn.execute("SELECT tmdb_id FROM shows WHERE in_plex = 1")
             if str(r["tmdb_id"] or "").isdigit()}
        try:
            s |= {("movie", int(r["tmdb_id"])) for r in conn.execute("SELECT tmdb_id FROM movies_owned WHERE tmdb_id IS NOT NULL")}
        except Exception:
            pass
    return s

