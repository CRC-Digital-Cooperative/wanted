"""Keep one row per real show.

A show can be added from TVmaze (search, What's on, a family request) before it
reaches Plex. Those rows have no Plex rating key. When the show later appears
in Plex, it must take over that row instead of becoming a second, separate
show; otherwise the TVmaze row keeps saying every episode is missing.

Matching order: shared ids (IMDb, TheTVDB, TMDB, TVmaze), then title + year
(“Dig (2026)” in Plex equals “Dig”, premiered 2026, on TVmaze).
"""
from __future__ import annotations

import re

from .util import norm_title

YEAR_IN_TITLE = re.compile(r"\s*\((?:19|20)\d{2}\)\s*$")


def title_key(title: str | None, year=None) -> tuple:
    t = title or ""
    m = re.search(r"\(((?:19|20)\d{2})\)\s*$", t)
    if m and not year:
        year = int(m.group(1))
    t = YEAR_IN_TITLE.sub("", t)
    try:
        year = int(year) if year else None
    except (TypeError, ValueError):
        year = None
    return norm_title(t), year


def _ids(row) -> dict:
    keys = row.keys() if hasattr(row, "keys") else row
    out = {}
    for k in ("imdb_id", "tvdb_id", "tmdb_id", "tvmaze_id"):
        v = row[k] if k in keys else None
        if v not in (None, "", 0, "0"):
            out[k] = str(v)
    return out


def find_orphan(conn, ids: dict, title: str, year) -> int | None:
    """A TVmaze-only row (no Plex rating key) that is this same show."""
    for k in ("imdb_id", "tvdb_id", "tmdb_id", "tvmaze_id"):
        v = ids.get(k)
        if v:
            r = conn.execute(
                f"SELECT id FROM shows WHERE plex_rating_key IS NULL AND CAST({k} AS TEXT) = ? ORDER BY id LIMIT 1",
                (str(v),),
            ).fetchone()
            if r:
                return r["id"]
    tk, ty = title_key(title, year)
    if not tk:
        return None
    hits = []
    for r in conn.execute("SELECT id, title, year, imdb_id, tvdb_id, tmdb_id FROM shows WHERE plex_rating_key IS NULL"):
        rk, ry = title_key(r["title"], r["year"])
        if rk != tk:
            continue
        if ty and ry and ty != ry:
            continue            # "Dig" (2015) is not "Dig (2026)"
        # Never link when both sides carry ids and none of them agree.
        theirs = _ids(r)
        shared = [k for k in ("imdb_id", "tvdb_id", "tmdb_id") if k in theirs and ids.get(k)]
        if shared and not any(theirs[k] == str(ids[k]) for k in shared):
            continue
        if not (ty and ry) and not shared:
            continue            # title alone, without a year, is too weak
        hits.append(r["id"])
    return hits[0] if len(hits) == 1 else None


def merge_into(conn, keep_id: int, drop_id: int) -> None:
    """Move everything that belongs to drop_id onto keep_id, then delete drop_id."""
    if keep_id == drop_id:
        return
    keep = conn.execute("SELECT * FROM shows WHERE id=?", (keep_id,)).fetchone()
    drop = conn.execute("SELECT * FROM shows WHERE id=?", (drop_id,)).fetchone()
    if not keep or not drop:
        return
    for k in ("tvmaze_id", "tvmaze_status", "imdb_id", "tvdb_id", "network"):
        if k in drop.keys() and drop[k] not in (None, "") and keep[k] in (None, ""):
            conn.execute(f"UPDATE shows SET {k}=? WHERE id=?", (drop[k], keep_id))
    for p in conn.execute("SELECT * FROM picks WHERE show_id=?", (drop_id,)).fetchall():
        mine = conn.execute("SELECT * FROM picks WHERE user_id=? AND show_id=?", (p["user_id"], keep_id)).fetchone()
        if mine:
            track = max(int(mine["track"]), int(p["track"]))
            who = p["requested_by"] if int(p["track"]) and not int(mine["track"]) else mine["requested_by"]
            conn.execute("UPDATE picks SET track=?, requested_by=? WHERE user_id=? AND show_id=?",
                         (track, who, p["user_id"], keep_id))
        else:
            conn.execute("INSERT INTO picks (user_id, show_id, track, requested_by) VALUES (?,?,?,?)",
                         (p["user_id"], keep_id, p["track"], p["requested_by"]))
    conn.execute("DELETE FROM picks WHERE show_id=?", (drop_id,))
    for table in ("ignores", "requests", "dontcare"):
        conn.execute(f"UPDATE {table} SET show_id=? WHERE show_id=?", (keep_id, drop_id))
    # Keep the earliest "first seen" for each missing episode, so it doesn't look new again.
    for r in conn.execute("SELECT season, episode, first_seen FROM wanted_first WHERE show_id=?", (drop_id,)).fetchall():
        mine = conn.execute("SELECT first_seen FROM wanted_first WHERE show_id=? AND season=? AND episode=?",
                            (keep_id, r["season"], r["episode"])).fetchone()
        if not mine:
            conn.execute("INSERT INTO wanted_first (show_id, season, episode, first_seen) VALUES (?,?,?,?)",
                         (keep_id, r["season"], r["episode"], r["first_seen"]))
        elif (r["first_seen"] or 0) < (mine["first_seen"] or 0):
            conn.execute("UPDATE wanted_first SET first_seen=? WHERE show_id=? AND season=? AND episode=?",
                         (r["first_seen"], keep_id, r["season"], r["episode"]))
    for table in ("wanted", "wanted_first", "upcoming", "show_seasons", "owned"):
        conn.execute(f"DELETE FROM {table} WHERE show_id=?", (drop_id,))
    conn.execute("DELETE FROM shows WHERE id=?", (drop_id,))


def relink_orphans(conn) -> list:
    """Merge every TVmaze-only row into the Plex row for the same show. Returns [(kept, dropped)]."""
    merged = []
    orphans = conn.execute(
        "SELECT * FROM shows WHERE plex_rating_key IS NULL"
    ).fetchall()
    for o in orphans:
        ids = _ids(o)
        target = None
        for k in ("tvmaze_id", "imdb_id", "tvdb_id", "tmdb_id"):
            v = ids.get(k)
            if not v:
                continue
            r = conn.execute(
                f"SELECT id FROM shows WHERE plex_rating_key IS NOT NULL AND CAST({k} AS TEXT) = ? ORDER BY id LIMIT 1",
                (v,),
            ).fetchone()
            if r:
                target = r["id"]
                break
        if target:
            merge_into(conn, target, o["id"])
            merged.append((target, o["id"]))
    return merged


def group_ids(conn, s) -> list:
    """All rows that are the same show (e.g. one copy in each of two Plex libraries)."""
    ids = {s["id"]}
    for k in ("tvmaze_id", "imdb_id", "tvdb_id", "tmdb_id"):
        v = s[k] if k in s.keys() else None
        if v not in (None, "", 0):
            for r in conn.execute(f"SELECT id FROM shows WHERE {k} = ?", (v,)):
                ids.add(r["id"])
    return sorted(ids)


def owned_rows_for(conn, s) -> list:
    ids = group_ids(conn, s)
    q = ",".join("?" * len(ids))
    rows = conn.execute(f"SELECT * FROM owned WHERE show_id IN ({q})", ids).fetchall()
    # The same episode in two libraries is one episode: keep one copy, so the spare can't be
    # matched by date to a different episode that neither library has.
    # A copy missing its title or airdate borrows them from another copy of the same episode.
    out, seen = [], {}
    for r in rows:
        r = dict(r)
        k = (r["season"], r["episode"])
        if r["season"] not in (None, 0) and r["episode"] is not None:
            if k in seen:
                kept = seen[k]
                for col in ("title", "airdate"):
                    if not kept.get(col) and r.get(col):
                        kept[col] = r[col]
                continue
            seen[k] = r
        out.append(r)
    return out
