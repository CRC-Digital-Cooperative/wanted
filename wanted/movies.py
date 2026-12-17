"""Movies tab: collection and franchise gaps in Plex movie libraries.

Plex is read-only. Collection data comes from TMDB, and only when a TMDB key
is configured. Picks (Track / Ignore) and requests are household-wide.
"""
from __future__ import annotations

import json
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from typing import Optional

from . import certs as C
from . import tmdb as T
from .db import db, meta_get, meta_set
from .plex import genre_tags as plex_genre_tags, ms_to_s as plex_ms_to_s, plex_get, plex_paginate
from .util import ids_from_guids, now_local_str, parse_date

UNRELEASED = {"rumored", "planned", "in production", "post production", "canceled"}
# Company / network hints for made-for-TV movies (Hallmark and friends).
TV_HINTS = (
    "hallmark", "crown media", "lifetime", "great american", "gac media", "up tv", "uptv",
    "disney channel", "disney television", "freeform", "abc family", "syfy", "hbo films",
    "a+e", "a&e", "nickelodeon productions", "cartoon network", "bet+", "ion television",
    "reelz", "tlc", "oprah winfrey network",
)
STREAM_HINTS = (
    "netflix", "prime video", "amazon mgm", "amazon studios", "apple studios", "apple tv",
    "apple original", "disney+", "hulu", "peacock", "paramount+", "max original", "hbo max",
    "tubi", "roku",
)
TYPE_LABEL = {"theatrical": "Theatrical", "streaming": "Streaming", "tv": "Made-for-TV", "other": "Other"}


class MovieState:
    def __init__(self):
        self.lock = threading.Lock()
        self.running = False
        self.message = ""
        self.error = ""
        self.current = 0
        self.total = 0

    def set(self, **kw):
        with self.lock:
            for k, v in kw.items():
                setattr(self, k, v)

    def snapshot(self) -> dict:
        with self.lock:
            return {"running": self.running, "message": self.message, "error": self.error,
                    "current": self.current, "total": self.total}


STATE = MovieState()
LOCK = threading.Lock()


# ---------------------------------------------------------------------------
# classification
# ---------------------------------------------------------------------------
def classify(detail: dict, country: str = "US") -> str:
    """theatrical / streaming / tv / other, from TMDB release_dates types.

    Types: 1 premiere, 2 theatrical (limited), 3 theatrical, 4 digital,
    5 physical, 6 TV. Company names break ties (e.g. Hallmark -> TV).
    """
    detail = detail or {}
    results = ((detail.get("release_dates") or {}).get("results")) or []
    by_c, all_t = {}, set()
    for r in results:
        ts = {int(x.get("type") or 0) for x in (r.get("release_dates") or [])}
        by_c[(r.get("iso_3166_1") or "").upper()] = ts
        all_t |= ts
    t = by_c.get(country.upper()) or all_t
    names = " | ".join((c.get("name") or "").lower() for c in (detail.get("production_companies") or []))
    tv_hint = any(h in names for h in TV_HINTS)
    stream_hint = any(h in names for h in STREAM_HINTS)
    if 3 in t:
        return "theatrical"
    if 6 in t:
        return "tv"
    if tv_hint:
        return "tv"
    if 2 in t:
        return "streaming" if (stream_hint and 4 in t) else "theatrical"
    if 4 in t or stream_hint:
        return "streaming"
    if 3 in all_t or 2 in all_t:
        return "theatrical"
    if 6 in all_t:
        return "tv"
    if 4 in all_t:
        return "streaming"
    return "other"


def is_released(release_date: str, status: str, today: Optional[date] = None) -> bool:
    today = today or date.today()
    d = parse_date(release_date)
    if (status or "").lower() in UNRELEASED:
        return False
    return bool(d and d <= today)


# ---------------------------------------------------------------------------
# refresh
# ---------------------------------------------------------------------------
def movie_sections(cfg) -> list:
    raw = plex_get(cfg, "/library/sections")
    dirs = [d for d in ((raw.get("MediaContainer") or {}).get("Directory") or []) if d.get("type") == "movie"]
    want = [n.lower() for n in (getattr(cfg, "movie_libraries", []) or [])]
    if want:
        picked = [d for d in dirs if (d.get("title") or "").lower() in want]
        if picked:
            return picked
    return dirs


def read_plex_movies(cfg, progress) -> list:
    out = []
    secs = movie_sections(cfg)
    for i, d in enumerate(secs, 1):
        progress(f"Reading movies from {d.get('title')} ({i}/{len(secs)})…")
        for m in plex_paginate(cfg, f"/library/sections/{d.get('key')}/all"):
            ext = ids_from_guids(m.get("Guid"))
            # Older Plex agents keep the id in the main guid.
            g = m.get("guid") or ""
            if not ext.get("tmdb") and "themoviedb://" in g:
                ext["tmdb"] = g.split("themoviedb://", 1)[1].split("?")[0]
            if not ext.get("imdb") and "imdb://" in g:
                ext["imdb"] = g.split("imdb://", 1)[1].split("?")[0]
            tid = None
            try:
                tid = int(ext.get("tmdb")) if ext.get("tmdb") else None
            except ValueError:
                tid = None
            out.append({
                "rating_key": str(m.get("ratingKey") or ""),
                "title": m.get("title") or "",
                "year": m.get("year"),
                "tmdb_id": tid,
                "imdb_id": ext.get("imdb"),
                "library": d.get("title"),
                "added_at": m.get("addedAt"),
                "thumb": m.get("thumb") or "",
                "view_count": m.get("viewCount"),
                "last_viewed_at": m.get("lastViewedAt"),
                "content_rating": m.get("contentRating") or "",
                "user_rating": m.get("userRating"),
                "duration": plex_ms_to_s(m.get("duration")),
                "genres": plex_genre_tags(m),
            })
    return out


def refresh_movies(cfg, progress=None, _have_lock: bool = False) -> dict:
    """Read Plex movie libraries and rebuild collection gaps from TMDB.

    _have_lock: the caller already holds LOCK (start_refresh claims it before saying "started")."""
    if not T.configured(cfg):
        if _have_lock:
            LOCK.release()
        return {"skipped": "no_key"}
    if not _have_lock and not LOCK.acquire(blocking=False):
        return {"skipped": "running"}

    def prog(msg, current=None, total=None):
        kw = {"message": msg}
        if current is not None:
            kw["current"] = current
        if total is not None:
            kw["total"] = total
        STATE.set(**kw)
        if progress:
            try:
                progress(msg, current=current, total=total)
            except TypeError:
                progress(msg)

    STATE.set(running=True, error="", message="Reading your movie libraries…", current=0, total=0)
    try:
        api = T.TMDB(cfg)
        from .mediaserver import read_movies
        owned = read_movies(cfg, prog)
        # IMDb-only items: ask TMDB for the matching id.
        need_find = [m for m in owned if not m["tmdb_id"] and m["imdb_id"]]
        for i, m in enumerate(need_find, 1):
            prog(f"Matching movies without a TMDB id ({i}/{len(need_find)})…", i, len(need_find))
            try:
                m["tmdb_id"] = api.find_imdb(m["imdb_id"])
            except T.TMDBAuthError:
                raise
            except Exception:
                pass
        with db() as conn:
            conn.execute("DELETE FROM movies_owned")
            conn.executemany(
                "INSERT OR REPLACE INTO movies_owned (rating_key, title, year, tmdb_id, imdb_id, library, added_at, thumb,"
                " view_count, last_viewed_at, content_rating, duration, genres) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                [(m["rating_key"], m["title"], m["year"], m["tmdb_id"], m["imdb_id"], m["library"],
                  m["added_at"], m["thumb"], m.get("view_count"), m.get("last_viewed_at"),
                  m.get("content_rating") or "", m.get("duration"), json.dumps(m.get("genres") or [])) for m in owned],
            )
            # Keep collection ownership in step with this inventory right away, so a TMDB
            # failure later in the refresh can't leave a movie you now have listed as missing.
            conn.execute(
                "UPDATE movie_parts SET owned = CASE WHEN tmdb_id IN (SELECT tmdb_id FROM movies_owned "
                "WHERE tmdb_id IS NOT NULL) THEN 1 ELSE 0 END")
            conn.execute("UPDATE movie_parts SET released = 1 WHERE owned = 1")
            from . import foryou as FY
            FY.migrate_movie_refs(conn)
        try:
            from . import ratings_import as RI
            RI.import_plex_movies(cfg, owned)
        except Exception:
            pass
        owned_ids = sorted({m["tmdb_id"] for m in owned if m["tmdb_id"]})
        # Which collection is each owned movie in? (cached 30 days)
        done = [0]
        coll_of = {}

        with db() as conn:   # last good answers, used when TMDB can't be read this time
            prev_coll_of = {r["tmdb_id"]: r["collection_id"] for r in conn.execute(
                "SELECT tmdb_id, collection_id FROM movie_parts")}
            prev_colls = {}
            for r in conn.execute("SELECT * FROM movie_collections"):
                prev_colls[r["id"]] = {"name": r["name"], "poster_path": r["poster_path"], "parts": []}
            for r in conn.execute("SELECT * FROM movie_parts"):
                if r["collection_id"] in prev_colls:
                    prev_colls[r["collection_id"]]["parts"].append(
                        {"id": r["tmdb_id"], "title": r["title"], "release_date": r["release_date"] or "",
                         "_prev": dict(r)})

        def look(tid):
            failed = False
            try:
                d = api.movie(tid)
            except T.TMDBAuthError:
                raise
            except Exception:
                d, failed = None, True
            done[0] += 1
            if done[0] % 25 == 0 or done[0] == len(owned_ids):
                prog(f"Checking movie collections on TMDB ({done[0]}/{len(owned_ids)})…", done[0], len(owned_ids))
            if failed:
                return tid, prev_coll_of.get(tid)   # couldn't ask: keep the collection it was in
            c = (d or {}).get("belongs_to_collection")
            return tid, (c or {}).get("id") if isinstance(c, dict) else None

        with ThreadPoolExecutor(max_workers=6) as ex:
            for tid, cid in ex.map(look, owned_ids):
                if cid:
                    coll_of[tid] = int(cid)
        cids = sorted(set(coll_of.values()))
        colls = {}
        for i, cid in enumerate(cids, 1):
            if i == 1 or i % 10 == 0 or i == len(cids):
                prog(f"Reading collections ({i}/{len(cids)})…", i, len(cids))
            try:
                c = api.collection(cid)
            except T.TMDBAuthError:
                raise
            except Exception:
                c = prev_colls.get(cid)   # couldn't read it: keep what we had
            if c and c.get("parts"):
                colls[cid] = c
        owned_set = set(owned_ids)
        missing_ids = sorted({p["id"] for c in colls.values() for p in c["parts"]
                              if p.get("id") and p["id"] not in owned_set})
        today = date.today()
        details = {}
        done[0] = 0

        def full(tid):
            try:
                d = api.movie_full(tid)
                # Unreleased titles change often; re-check them sooner.
                if d and not is_released(d.get("release_date") or "", d.get("status") or "", today):
                    d = api.get(f"/movie/{int(tid)}", {"language": "en-US", "append_to_response": "release_dates"},
                                f"moviefull-{int(tid)}", 48)
            except T.TMDBAuthError:
                raise
            except Exception:
                d = None
            done[0] += 1
            if done[0] % 20 == 0 or done[0] == len(missing_ids):
                prog(f"Reading release info for missing movies ({done[0]}/{len(missing_ids)})…", done[0], len(missing_ids))
            return tid, d

        with ThreadPoolExecutor(max_workers=6) as ex:
            for tid, d in ex.map(full, missing_ids):
                if d:
                    details[tid] = d
        now = datetime.now(timezone.utc).isoformat()
        rows = []
        for cid, c in colls.items():
            for p in c["parts"]:
                tid = p.get("id")
                if not tid:
                    continue
                d = details.get(tid) or {}
                old = p.get("_prev") or {}
                rd = d.get("release_date") or p.get("release_date") or ""
                status = d.get("status") or old.get("status") or ("Released" if tid in owned_set else "")
                is_owned = tid in owned_set
                released = 1 if (is_owned or is_released(rd, status, today) or (not d and old.get("released"))) else 0
                rtype = classify(d, getattr(cfg, "tmdb_country", "US")) if d else (old.get("release_type") or "")
                year = int(rd[:4]) if rd[:4].isdigit() else None
                rows.append((cid, tid, d.get("title") or p.get("title") or "", year, rd, status, rtype,
                             released, 1 if is_owned else 0))
        with db() as conn:
            conn.execute("DELETE FROM movie_collections")
            conn.execute("DELETE FROM movie_parts")
            conn.executemany(
                "INSERT OR REPLACE INTO movie_collections (id, name, poster_path, updated_at) VALUES (?,?,?,?)",
                [(cid, c.get("name") or "", c.get("poster_path") or "", now) for cid, c in colls.items()],
            )
            conn.executemany(
                "INSERT OR REPLACE INTO movie_parts (collection_id, tmdb_id, title, year, release_date, status,"
                " release_type, released, owned) VALUES (?,?,?,?,?,?,?,?,?)", rows,
            )
            # Content ratings for missing movies come free with the release info read above.
            country = getattr(cfg, "tmdb_country", "US")
            for tid, d in details.items():
                res = C.from_detail(d)
                if res is not None:
                    C.store(conn, tid, C.from_release_dates(res, country), country)
            meta_set(conn, "movies_last_refresh", now_local_str())
            meta_set(conn, "movies_error", "")
        STATE.set(running=False, message="", current=0, total=0)
        return {"owned": len(owned), "collections": len(colls), "tmdb_calls": api.calls}
    except Exception as e:
        msg = str(e) if isinstance(e, (T.TMDBAuthError,)) else f"Movie refresh failed ({type(e).__name__})."
        if not isinstance(e, T.TMDBAuthError):
            traceback.print_exc()
        with db() as conn:
            meta_set(conn, "movies_error", msg)
        STATE.set(running=False, error=msg, message="")
        return {"error": msg}
    finally:
        STATE.set(running=False)
        LOCK.release()


def start_refresh(cfg) -> bool:
    """Start a movie refresh in the background. False (nothing started) if one is already running."""
    if STATE.running or not LOCK.acquire(blocking=False):
        return False
    try:
        threading.Thread(target=refresh_movies, args=(cfg,), kwargs={"_have_lock": True}, daemon=True).start()
    except BaseException:
        LOCK.release()
        raise
    return True


# ---------------------------------------------------------------------------
# payload
# ---------------------------------------------------------------------------
def _picks(conn) -> dict:
    return {r["tmdb_id"]: r["state"] for r in conn.execute("SELECT tmdb_id, state FROM movie_picks")}


def _latest_requests(conn, user_id=None) -> dict:
    q = "SELECT * FROM movie_requests"
    args = ()
    if user_id is not None:
        q += " WHERE requested_by = ?"
        args = (user_id,)
    out = {}
    for r in conn.execute(q + " ORDER BY id DESC", args):
        out.setdefault(r["tmdb_id"], {"id": r["id"], "status": r["status"]})
    return out


def payload(cfg, user: dict) -> dict:
    snap = STATE.snapshot()
    base = {
        "configured": T.configured(cfg),
        "state": snap,
        "auth": "read_token" if cfg.tmdb_read_token else ("api_key" if cfg.tmdb_api_key else ""),
    }
    with db() as conn:
        base["last_refresh"] = meta_get(conn, "movies_last_refresh", "") or ""
        base["error"] = snap.get("error") or meta_get(conn, "movies_error", "") or ""
        base["owned_total"] = conn.execute("SELECT COUNT(*) c FROM movies_owned").fetchone()["c"]
        if not base["configured"]:
            base["collections"] = []
            return base
        picks = _picks(conn)
        mine = _latest_requests(conn, user["id"]) if user.get("role") != "admin" else {}
        anyreq = _latest_requests(conn)
        owned_by_tmdb, owned_cert = {}, {}
        for r in conn.execute("SELECT rating_key, tmdb_id, content_rating FROM movies_owned WHERE tmdb_id IS NOT NULL"):
            owned_by_tmdb.setdefault(r["tmdb_id"], r["rating_key"])
            if r["content_rating"]:
                owned_cert.setdefault(r["tmdb_id"], C.plex_label(r["content_rating"]))
        certs = C.known(conn, [r["tmdb_id"] for r in conn.execute("SELECT DISTINCT tmdb_id FROM movie_parts")]
                        + [r["tmdb_id"] for r in conn.execute("SELECT tmdb_id FROM foryou_movies")],
                        getattr(cfg, "tmdb_country", "US"), any_age=True)
        colls = []
        for c in conn.execute("SELECT * FROM movie_collections"):
            parts = conn.execute(
                "SELECT * FROM movie_parts WHERE collection_id = ? ORDER BY CASE WHEN COALESCE(release_date, '') = '' THEN '9999' ELSE release_date END, title",
                (c["id"],),
            ).fetchall()
            if len(parts) < 2 or not any(p["owned"] for p in parts):
                continue
            owned, missing = [], []
            for p in parts:
                item = {"tmdb_id": p["tmdb_id"], "title": p["title"], "year": p["year"],
                        "release_date": p["release_date"] or ""}
                if p["owned"]:
                    item["rating_key"] = owned_by_tmdb.get(p["tmdb_id"])
                    item["cert"] = owned_cert.get(p["tmdb_id"]) or certs.get(p["tmdb_id"], "")
                    owned.append(item)
                else:
                    item.update({
                        "release_type": p["release_type"] or "other",
                        "cert": certs.get(p["tmdb_id"], ""),
                        "released": bool(p["released"]),
                        "upcoming": not p["released"],
                        "status": p["status"] or "",
                        "pick": picks.get(p["tmdb_id"], ""),
                        "my_request": (mine.get(p["tmdb_id"]) or {}).get("status", ""),
                        "requested": bool(anyreq.get(p["tmdb_id"])),
                    })
                    missing.append(item)
            colls.append({
                "id": c["id"], "name": c["name"], "has_poster": bool(c["poster_path"]),
                "owned": owned, "missing": missing,
            })
        colls.sort(key=lambda c: (0 if any(m["released"] and m["pick"] != "ignore" for m in c["missing"]) else 1,
                                  c["name"].lower()))
        fy = foryou_collection(conn, picks, mine, anyreq, certs)
        if fy:
            colls.insert(0, fy)
        base["collections"] = colls
        base["type_labels"] = TYPE_LABEL
    # A few TMDB lookups for listed movies that have no rating stored yet (e.g. picked before 12.01b).
    if not snap.get("running"):
        todo = [m for c in base["collections"] for m in (c["missing"] + c["owned"]) if not m.get("cert")]
        if todo:
            C.fill(cfg, todo, max_new=24)
    return base


def poster_for(cfg, cid: int):
    with db() as conn:
        row = conn.execute("SELECT poster_path FROM movie_collections WHERE id = ?", (int(cid),)).fetchone()
    if not row or not row["poster_path"] or not T.configured(cfg):
        return None
    return T.TMDB(cfg).poster(f"collection-{int(cid)}", row["poster_path"])


def owned_poster(cfg, rating_key: str):
    """Plex poster for an owned movie (cached on disk)."""
    from .db import POSTER_DIR
    from .mediaserver import poster_bytes as plex_bytes
    import re
    rk = re.sub(r"[^0-9A-Za-z]", "", str(rating_key))[:64]
    if not rk:
        return None
    dest = POSTER_DIR / "movies" / f"{rk}.jpg"
    if dest.exists() and dest.stat().st_size:
        return dest
    with db() as conn:
        row = conn.execute("SELECT thumb FROM movies_owned WHERE rating_key = ?", (rk,)).fetchone()
    if not row or not row["thumb"]:
        return None
    data = plex_bytes(cfg, row["thumb"])
    if not data:
        return None
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)
    return dest


# ---------------------------------------------------------------------------
# picks and requests
# ---------------------------------------------------------------------------
FORYOU_NAME = "Picked from For You"


def _part(conn, tmdb_id: int):
    row = conn.execute("SELECT p.*, c.name AS cname FROM movie_parts p JOIN movie_collections c ON c.id = p.collection_id"
                       " WHERE p.tmdb_id = ? LIMIT 1", (int(tmdb_id),)).fetchone()
    if row:
        return row
    # Movies added from For You aren't in a collection.
    f = conn.execute("SELECT * FROM foryou_movies WHERE tmdb_id = ?", (int(tmdb_id),)).fetchone()
    if not f:
        return None
    owned = bool(conn.execute("SELECT 1 FROM movies_owned WHERE tmdb_id = ?", (int(tmdb_id),)).fetchone())
    return {"tmdb_id": f["tmdb_id"], "title": f["title"], "year": f["year"], "release_date": f["release_date"] or "",
            "owned": 1 if owned else 0, "released": 1 if is_released(f["release_date"] or "", "") else 0,
            "cname": FORYOU_NAME, "status": "", "release_type": "other"}


def foryou_collection(conn, picks: dict, mine: dict, anyreq: dict, certs: Optional[dict] = None) -> Optional[dict]:
    """A pseudo-collection listing movies picked from For You that aren't in Plex yet."""
    rows = conn.execute("SELECT * FROM foryou_movies ORDER BY title COLLATE NOCASE").fetchall()
    missing = []
    for f in rows:
        if conn.execute("SELECT 1 FROM movies_owned WHERE tmdb_id = ?", (f["tmdb_id"],)).fetchone():
            continue
        if conn.execute("SELECT 1 FROM movie_parts WHERE tmdb_id = ?", (f["tmdb_id"],)).fetchone():
            continue   # it's in a real collection, listed there
        rel = is_released(f["release_date"] or "", "")
        missing.append({
            "tmdb_id": f["tmdb_id"], "title": f["title"], "year": f["year"], "release_date": f["release_date"] or "",
            "release_type": "other", "released": rel, "upcoming": not rel, "status": "",
            "cert": (certs or {}).get(f["tmdb_id"], ""),
            "pick": picks.get(f["tmdb_id"], ""),
            "my_request": (mine.get(f["tmdb_id"]) or {}).get("status", ""),
            "requested": bool(anyreq.get(f["tmdb_id"])),
        })
    if not missing:
        return None
    return {"id": 0, "name": FORYOU_NAME, "has_poster": False, "owned": [], "missing": missing, "foryou": True}


def set_pick(tmdb_id: int, state: str, actor: str = "") -> None:
    if state not in ("track", "ignore", ""):
        raise ValueError("Pick Track, Ignore, or clear.")
    with db() as conn:
        part = _part(conn, tmdb_id)
        if not part:
            raise ValueError("That movie isn’t in any collection on the list. Refresh movies and try again.")
        _set_pick_conn(conn, tmdb_id, state, part["title"], part["year"], actor)


def _set_pick_conn(conn, tmdb_id, state, title, year, actor):
    if not state:
        conn.execute("DELETE FROM movie_picks WHERE tmdb_id = ?", (int(tmdb_id),))
    else:
        conn.execute(
            "INSERT OR REPLACE INTO movie_picks (tmdb_id, state, title, year, changed_by, changed_at) VALUES (?,?,?,?,?,?)",
            (int(tmdb_id), state, title, year, actor, now_local_str()),
        )


def create_request(user: dict, tmdb_id: int, note: str, auto: bool) -> dict:
    note = (note or "").strip()
    if len(note) > 280:
        raise ValueError("Keep the note under 280 characters.")
    with db() as conn:
        part = _part(conn, tmdb_id)
        if not part:
            raise ValueError("That movie isn’t on the Movies list. Ask the admin to refresh movies.")
        if part["owned"]:
            raise ValueError("That movie is already in Plex.")
        cur = conn.execute("SELECT state FROM movie_picks WHERE tmdb_id = ?", (int(tmdb_id),)).fetchone()
        prev = cur["state"] if cur else ""
        if prev == "track":
            raise ValueError("That movie is already being tracked.")
        now = now_local_str()
        status = "added" if auto else "pending"
        rid = conn.execute(
            "INSERT INTO movie_requests (tmdb_id, title, year, collection, requested_by, note, status, auto, seen,"
            " prev_state, created_at, decided_at) VALUES (?,?,?,?,?,?,?,?,0,?,?,?)",
            (int(tmdb_id), part["title"], part["year"], part["cname"], user["id"], note, status,
             1 if auto else 0, prev, now, now if auto else None),
        ).lastrowid
        if auto:
            _set_pick_conn(conn, tmdb_id, "track", part["title"], part["year"], user.get("name", ""))
        return request_public(conn, conn.execute("SELECT * FROM movie_requests WHERE id = ?", (rid,)).fetchone())


def request_public(conn, r) -> dict:
    who = conn.execute("SELECT name FROM users WHERE id = ?", (r["requested_by"],)).fetchone()
    dec = conn.execute("SELECT name FROM users WHERE id = ?", (r["decided_by"],)).fetchone() if r["decided_by"] else None
    in_plex = bool(conn.execute("SELECT 1 FROM movies_owned WHERE tmdb_id = ?", (r["tmdb_id"],)).fetchone())
    return {
        "id": r["id"], "kind": "movie", "tmdb_id": r["tmdb_id"], "title": r["title"], "year": r["year"],
        "collection": r["collection"] or "", "note": r["note"] or "", "status": r["status"],
        "auto": bool(r["auto"]), "seen": bool(r["seen"]), "created_at": r["created_at"] or "",
        "decided_at": r["decided_at"] or "", "requested_by": r["requested_by"],
        "requested_by_name": who["name"] if who else "(removed person)",
        "decided_by_name": dec["name"] if dec else None, "in_plex": in_plex,
        "cert": C.labels(conn, [r["tmdb_id"]]).get(int(r["tmdb_id"] or 0), ""),
    }


def list_requests(user: dict) -> list:
    with db() as conn:
        if user.get("role") == "admin":
            rows = conn.execute("SELECT * FROM movie_requests ORDER BY id DESC").fetchall()
        else:
            rows = conn.execute("SELECT * FROM movie_requests WHERE requested_by = ? ORDER BY id DESC",
                                (user["id"],)).fetchall()
        return [request_public(conn, r) for r in rows]


def _still_requests_pick(conn, tid) -> bool:
    """True while the movie's pick is still the Track the request set (not changed by hand since)."""
    cur = conn.execute("SELECT state FROM movie_picks WHERE tmdb_id = ?", (tid,)).fetchone()
    return bool(cur and cur["state"] == "track")


def decide(req_id: int, action: str, admin: dict) -> dict:
    with db() as conn:
        r = conn.execute("SELECT * FROM movie_requests WHERE id = ?", (int(req_id),)).fetchone()
        if not r:
            raise ValueError("That request was not found.")
        now = now_local_str()
        tid, title, year = r["tmdb_id"], r["title"], r["year"]
        if action == "approve" and r["status"] == "pending":
            cur = conn.execute("SELECT state FROM movie_picks WHERE tmdb_id = ?", (tid,)).fetchone()
            conn.execute("UPDATE movie_requests SET status='approved', prev_state=?, decided_by=?, decided_at=?, seen=1"
                         " WHERE id=?", (cur["state"] if cur else "", admin["id"], now, r["id"]))
            _set_pick_conn(conn, tid, "track", title, year, admin.get("name", ""))
        elif action in ("untrack", "decline"):
            new = "untracked" if action == "untrack" else "declined"
            if r["status"] in ("added", "approved") and _still_requests_pick(conn, tid):
                _set_pick_conn(conn, tid, r["prev_state"] or "", title, year, admin.get("name", ""))
            conn.execute("UPDATE movie_requests SET status=?, decided_by=?, decided_at=?, seen=1 WHERE id=?",
                         (new, admin["id"], now, r["id"]))
        elif action == "undo":
            if r["auto"] and r["status"] in ("untracked", "declined"):
                conn.execute("UPDATE movie_requests SET status='added', decided_by=NULL, decided_at=? WHERE id=?",
                             (now, r["id"]))
                _set_pick_conn(conn, tid, "track", title, year, admin.get("name", ""))
            else:
                if r["status"] == "approved" and _still_requests_pick(conn, tid):
                    _set_pick_conn(conn, tid, r["prev_state"] or "", title, year, admin.get("name", ""))
                conn.execute("UPDATE movie_requests SET status='pending', decided_by=NULL, decided_at=NULL WHERE id=?",
                             (r["id"],))
        else:
            raise ValueError("Unknown action.")
        return request_public(conn, conn.execute("SELECT * FROM movie_requests WHERE id = ?", (r["id"],)).fetchone())


def tracked_for_export(conn) -> list:
    """Tracked movies that are released and still not in Plex."""
    rows = conn.execute(
        """SELECT DISTINCT p.tmdb_id, p.title, p.year FROM movie_parts p
           JOIN movie_picks k ON k.tmdb_id = p.tmdb_id AND k.state = 'track'
           WHERE p.owned = 0 AND p.released = 1 ORDER BY p.title COLLATE NOCASE"""
    ).fetchall()
    out = [dict(r) for r in rows]
    seen = {r["tmdb_id"] for r in out}
    for f in conn.execute(
        """SELECT f.tmdb_id, f.title, f.year, f.release_date FROM foryou_movies f
           JOIN movie_picks k ON k.tmdb_id = f.tmdb_id AND k.state = 'track' ORDER BY f.title COLLATE NOCASE"""
    ):
        if f["tmdb_id"] in seen or not is_released(f["release_date"] or "", ""):
            continue
        if conn.execute("SELECT 1 FROM movies_owned WHERE tmdb_id = ?", (f["tmdb_id"],)).fetchone():
            continue
        out.append({"tmdb_id": f["tmdb_id"], "title": f["title"], "year": f["year"]})
    return out
