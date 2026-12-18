"""Import star ratings from Plex or Jellyfin — read-only, never written back.

* Plex keeps ratings as userRating 0–10 on library items (half stars are odd
  numbers). The library reads Wanted already does return the ratings of the
  account whose token is configured (the server owner), so those go to the
  person linked to the owner's Plex account (account 1), or to the household
  admin when nobody is linked. Plex's server API doesn't expose other Home or
  managed users' ratings without their own plex.tv token, so those can't be read.
* Jellyfin keeps UserData.Rating (0–10) and IsFavorite per user. Each person
  linked to a Jellyfin user under Settings → Watch history gets that user's
  ratings; favourites without a rating count as 5 stars.

Imported ratings feed For You, What to watch and Watching together. A rating
made in Wanted always wins over the imported one for that person.
"""
from __future__ import annotations

import threading
import time
from typing import Iterable, Optional

from .db import db, household_uid

SOURCES = {"plex": "Plex", "jellyfin": "Jellyfin"}


def to_stars(value) -> Optional[int]:
    """0–10 (Plex userRating, Jellyfin Rating) -> 1–5 stars; None for unrated/0."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if v <= 0:
        return None
    return max(1, min(5, int(v / 2 + 0.5)))


def movie_ref(tmdb_id, rating_key) -> str:
    return str(int(tmdb_id)) if tmdb_id else "rk:" + str(rating_key)


def owner_people(conn, owner_account: int = 1) -> list:
    """People who get the Plex token owner's ratings."""
    ids = [r["id"] for r in conn.execute("SELECT id FROM users WHERE plex_account_id = ?", (owner_account,))]
    if ids:
        return ids
    return [fallback_person(conn)]


def fallback_person(conn) -> int:
    """Nobody linked: the first admin (family mode), else the single user."""
    admin = conn.execute("SELECT id FROM users WHERE role = 'admin' ORDER BY id LIMIT 1").fetchone()
    return admin["id"] if admin else household_uid(conn)


def replace_rows(conn, user_ids: Iterable[int], kind: Optional[str], source: str, rows: list) -> int:
    """Swap one person's imported ratings of one kind (or all kinds) for a fresh set."""
    n = 0
    for uid in user_ids:
        if kind:
            conn.execute("DELETE FROM imported_ratings WHERE user_id=? AND kind=? AND source=?", (uid, kind, source))
        else:
            conn.execute("DELETE FROM imported_ratings WHERE user_id=? AND source=?", (uid, source))
        now = time.time()
        conn.executemany(
            "INSERT OR REPLACE INTO imported_ratings (user_id, kind, ref, stars, source, title, year, tmdb_id, imported_at)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            [(uid, r["kind"], r["ref"], r["stars"], source, r.get("title"), r.get("year"), r.get("tmdb_id"), now) for r in rows])
        n += len(rows)
    return n


def clear_all(conn) -> None:
    conn.execute("DELETE FROM imported_ratings")


def drop_others(conn, keep_ids: Iterable[int], kind: Optional[str], source: str) -> None:
    """Forget imported rows for people who no longer get this source (e.g. after re-linking)."""
    keep = list(dict.fromkeys(int(i) for i in keep_ids)) or [-1]
    ph = ",".join("?" * len(keep))
    if kind:
        conn.execute(f"DELETE FROM imported_ratings WHERE source=? AND kind=? AND user_id NOT IN ({ph})", [source, kind] + keep)
    else:
        conn.execute(f"DELETE FROM imported_ratings WHERE source=? AND user_id NOT IN ({ph})", [source] + keep)


def plex_show_rows(conn, plex_shows: list) -> list:
    out = []
    for s in plex_shows or []:
        st = to_stars(s.get("userRating"))
        rk = str(s.get("ratingKey") or "")
        if not st or not rk:
            continue
        row = conn.execute("SELECT id, title, year, tmdb_id FROM shows WHERE plex_rating_key = ?", (rk,)).fetchone()
        if row:
            tid = str(row["tmdb_id"] or "")
            out.append({"kind": "show", "ref": str(row["id"]), "stars": st, "title": row["title"], "year": row["year"],
                        "tmdb_id": int(tid) if tid.isdigit() else None})
    return out


def movie_rows(owned: list, key: str = "user_rating") -> list:
    out = []
    for m in owned or []:
        st = to_stars(m.get(key))
        if not st or not (m.get("tmdb_id") or m.get("rating_key")):
            continue
        out.append({"kind": "movie", "ref": movie_ref(m.get("tmdb_id"), m.get("rating_key")), "stars": st,
                    "title": m.get("title"), "year": m.get("year"), "tmdb_id": m.get("tmdb_id")})
    return out


# Held while imported ratings are written, and while Settings turns import off and clears
# them, so an import already under way can't put them back after the opt-out.
IMPORT_LOCK = threading.RLock()


def _on(cfg) -> bool:
    return bool(getattr(cfg, "import_ratings", True))


def import_plex_shows(cfg, plex_shows: list) -> int:
    if not _on(cfg) or (getattr(cfg, "media_backend", "plex") or "plex") != "plex":
        return 0
    with IMPORT_LOCK, db() as conn:
        if not _on(cfg):
            return 0
        people = owner_people(conn)
        drop_others(conn, people, "show", "plex")
        conn.execute("DELETE FROM imported_ratings WHERE source='jellyfin'")
        return replace_rows(conn, people, "show", "plex", plex_show_rows(conn, plex_shows))


def import_plex_movies(cfg, owned: list) -> int:
    if not _on(cfg) or (getattr(cfg, "media_backend", "plex") or "plex") != "plex":
        return 0
    with IMPORT_LOCK, db() as conn:
        if not _on(cfg):
            return 0
        people = owner_people(conn)
        drop_others(conn, people, "movie", "plex")
        return replace_rows(conn, people, "movie", "plex", movie_rows(owned))


def _clean(it: dict) -> str:
    from .jellyfin import clean_name
    return clean_name(it)


def jellyfin_rows(conn, items: list) -> list:
    """Jellyfin Series/Movie items with UserData -> rating rows (Rating first, else IsFavorite = 5)."""
    out = []
    for it in items or []:
        ud = it.get("UserData") or {}
        st = to_stars(ud.get("Rating"))
        if not st and ud.get("IsFavorite"):
            st = 5
        if not st:
            continue
        iid = str(it.get("Id") or "")
        if it.get("Type") == "Series":
            row = conn.execute("SELECT id, title, year, tmdb_id FROM shows WHERE plex_rating_key = ?", (iid,)).fetchone()
            if row:
                tid = str(row["tmdb_id"] or "")
                out.append({"kind": "show", "ref": str(row["id"]), "stars": st, "title": row["title"], "year": row["year"],
                            "tmdb_id": int(tid) if tid.isdigit() else None})
        elif it.get("Type") == "Movie":
            pid = {str(k).lower(): v for k, v in (it.get("ProviderIds") or {}).items()}
            tid = int(pid["tmdb"]) if str(pid.get("tmdb") or "").isdigit() else None
            if not tid:
                r = conn.execute("SELECT tmdb_id FROM movies_owned WHERE rating_key = ?", (iid,)).fetchone()
                tid = int(r["tmdb_id"]) if r and r["tmdb_id"] else None
            out.append({"kind": "movie", "ref": movie_ref(tid, iid), "stars": st, "title": _clean(it),
                        "year": it.get("ProductionYear"), "tmdb_id": tid})
    return out


def import_jellyfin(cfg) -> int:
    """Read every linked person's Jellyfin ratings (and the household user's for unlinked admins)."""
    if not getattr(cfg, "import_ratings", True) or getattr(cfg, "media_backend", "plex") != "jellyfin":
        return 0
    from . import jellyfin as J
    us = J.users(cfg, strict=True)   # a failed read raises: never treat it as "nobody is linked"
    by_num = {J.account_num(u["Id"]): u["Id"] for u in us}
    with db() as conn:
        links = {}
        for r in conn.execute("SELECT id, plex_account_id FROM users WHERE plex_account_id IS NOT NULL AND plex_account_id > 0"):
            if int(r["plex_account_id"]) in by_num:
                links.setdefault(by_num[int(r["plex_account_id"])], []).append(r["id"])
        hid = fallback_person(conn)
        if not any(hid in v for v in links.values()):
            house = J.household_user(cfg, us)
            if house:
                links.setdefault(house, []).append(hid)
    with IMPORT_LOCK, db() as conn:
        if not _on(cfg):
            return 0
        drop_others(conn, [p for ps in links.values() for p in ps], None, "jellyfin")
        conn.execute("DELETE FROM imported_ratings WHERE source='plex'")
    n = 0
    for jf_uid, people in links.items():
        try:
            items = J.paginate(cfg, {"UserId": jf_uid, "Recursive": "true", "IncludeItemTypes": "Movie,Series",
                                     "Fields": "ProviderIds", "EnableUserData": "true", "EnableImageTypes": ""},
                               strict=True)
        except J.JellyfinError:
            continue   # an incomplete list: keep this person's ratings as they were
        with IMPORT_LOCK, db() as conn:
            if not _on(cfg):
                return n
            n += replace_rows(conn, people, None, "jellyfin", jellyfin_rows(conn, items))
    return n


# ---------------------------------------------------------------------------
# reading: Wanted's own ratings win over imported ones
# ---------------------------------------------------------------------------
def effective(conn, user_ids: list) -> list:
    """Rows like the ratings table (+ "source": "app" | "plex" | "jellyfin"), newest first."""
    if not user_ids:
        return []
    ph = ",".join("?" * len(user_ids))
    out, seen = [], set()
    for r in conn.execute(f"SELECT * FROM ratings WHERE user_id IN ({ph}) ORDER BY rated_at DESC", list(user_ids)):
        seen.add((r["user_id"], r["kind"], r["ref"]))
        out.append({k: r[k] for k in r.keys()} | {"source": "app"})
    for r in conn.execute(f"SELECT * FROM imported_ratings WHERE user_id IN ({ph}) ORDER BY imported_at DESC", list(user_ids)):
        if (r["user_id"], r["kind"], r["ref"]) in seen:
            continue
        out.append({"user_id": r["user_id"], "kind": r["kind"], "ref": r["ref"], "stars": int(r["stars"]),
                    "title": r["title"], "year": r["year"], "tmdb_id": r["tmdb_id"], "rated_at": r["imported_at"],
                    "source": r["source"]})
    # One newest-first list (the app's own rating still wins for the same title, above).
    out.sort(key=lambda r: float(r.get("rated_at") or 0), reverse=True)
    return out


def imported_map(conn, user_id: int) -> dict:
    """{"movie:603": {"stars": 4, "source": "Plex"}} for imported ratings this person hasn't overridden."""
    mine = {(r["kind"], r["ref"]) for r in conn.execute("SELECT kind, ref FROM ratings WHERE user_id = ?", (user_id,))}
    return {f"{r['kind']}:{r['ref']}": {"stars": int(r["stars"]), "source": SOURCES.get(r["source"], r["source"])}
            for r in conn.execute("SELECT kind, ref, stars, source FROM imported_ratings WHERE user_id = ?", (user_id,))
            if (r["kind"], r["ref"]) not in mine}
