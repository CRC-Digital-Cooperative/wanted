"""Household people and show requests. Tracking stays household-wide."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Optional

from . import refresh as R
from .auth import hash_pin, valid_pin, verify_pin
from .db import POSTER_DIR, db, household_uid, meta_get, meta_set
from .util import now_local_str

VISIBLE_ROLES = ("admin", "member")


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def user_row(conn, user_id: int):
    return conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()


def public_user(row) -> Optional[dict]:
    if not row:
        return None
    return {
        "id": row["id"],
        "name": row["name"],
        "role": row["role"] if "role" in row.keys() else None,
        "has_pin": bool(row["pin_hash"]),
    }


def needs_setup(family_mode: bool, conn=None) -> bool:
    if not family_mode:
        return False

    def _check(c):
        n = c.execute("SELECT COUNT(*) c FROM users WHERE role = 'admin'").fetchone()["c"]
        return n == 0

    if conn is not None:
        return _check(conn)
    with db() as c:
        return _check(c)


def login_users() -> list:
    with db() as conn:
        rows = conn.execute(
            "SELECT id, name, role, pin_hash FROM users WHERE role IN ('admin', 'member') ORDER BY id"
        )
        return [
            {"id": r["id"], "name": r["name"], "role": r["role"], "has_pin": bool(r["pin_hash"])}
            for r in rows
        ]


def find_user_by_name(name: str):
    with db() as conn:
        return conn.execute(
            "SELECT * FROM users WHERE name = ? COLLATE NOCASE", ((name or "").strip(),)
        ).fetchone()


def create_admin(name: str, pin: str) -> dict:
    name = (name or "").strip()
    if not name:
        raise ValueError("Name is required.")
    if not valid_pin(pin, required=True):
        raise ValueError("Choose a PIN of 4 to 6 digits.")
    with db() as conn:
        # Take the write lock before checking, so two setups at once can't both make an admin.
        conn.execute("BEGIN IMMEDIATE")
        if not needs_setup(True, conn):
            raise ValueError("An admin account already exists.")
        existing = conn.execute(
            "SELECT * FROM users WHERE name = ? COLLATE NOCASE", (name,)
        ).fetchone()
        hashed = hash_pin(pin)
        if existing:
            conn.execute(
                "UPDATE users SET name = ?, pin_hash = ?, role = 'admin' WHERE id = ?",
                (name, hashed, existing["id"]),
            )
            uid = existing["id"]
        else:
            uid = next_user_id(conn)
            conn.execute(
                "INSERT INTO users (id, name, pin_hash, created_at, role) VALUES (?, ?, ?, ?, 'admin')",
                (uid, name, hashed, utc_now()),
            )
        row = user_row(conn, uid)
    return public_user(row)


def list_people() -> list:
    with db() as conn:
        rows = conn.execute(
            "SELECT id, name, role, pin_hash, created_at FROM users WHERE role IN ('admin', 'member') ORDER BY id"
        )
        return [
            {
                "id": r["id"],
                "name": r["name"],
                "role": r["role"],
                "has_pin": bool(r["pin_hash"]),
                "created_at": r["created_at"] or "",
            }
            for r in rows
        ]


def add_person(name: str, pin: str = "", role: str = "member") -> dict:
    name = (name or "").strip()
    role = (role or "member").strip().lower()
    if role not in VISIBLE_ROLES:
        raise ValueError("Role must be admin or member.")
    if not name:
        raise ValueError("Name is required.")
    if pin and not valid_pin(pin, required=False):
        raise ValueError("PIN must be 4 to 6 digits, or left blank.")
    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")  # the name check and the new ID are decided together
        exists = conn.execute(
            "SELECT id FROM users WHERE name = ? COLLATE NOCASE", (name,)
        ).fetchone()
        if exists:
            raise ValueError("That name is already in use.")
        uid = next_user_id(conn)
        conn.execute(
            "INSERT INTO users (id, name, pin_hash, created_at, role) VALUES (?, ?, ?, ?, ?)",
            (uid, name, hash_pin(pin) if pin else None, utc_now(), role),
        )
        row = user_row(conn, uid)
    return public_user(row)


def update_person(person_id: int, name: Optional[str] = None, pin=None, role: Optional[str] = None) -> dict:
    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")  # the last-admin check and the write happen together
        row = user_row(conn, person_id)
        if not row or (row["role"] not in VISIBLE_ROLES):
            raise ValueError("That person was not found.")
        new_name = (name if name is not None else row["name"]).strip()
        if not new_name:
            raise ValueError("Name is required.")
        other = conn.execute(
            "SELECT id FROM users WHERE name = ? COLLATE NOCASE AND id != ?",
            (new_name, person_id),
        ).fetchone()
        if other:
            raise ValueError("That name is already in use.")
        new_role = row["role"]
        if role is not None:
            role = role.strip().lower()
            if role not in VISIBLE_ROLES:
                raise ValueError("Role must be admin or member.")
            if row["role"] == "admin" and role != "admin":
                admins = conn.execute(
                    "SELECT COUNT(*) c FROM users WHERE role = 'admin'"
                ).fetchone()["c"]
                if admins <= 1:
                    raise ValueError("You need at least one admin.")
            new_role = role
        pin_hash = row["pin_hash"]
        if pin is not None:
            pin = str(pin)
            if pin == "":
                pin_hash = None
            elif not valid_pin(pin, required=False):
                raise ValueError("PIN must be 4 to 6 digits, or left blank.")
            else:
                pin_hash = hash_pin(pin)
        conn.execute(
            "UPDATE users SET name = ?, pin_hash = ?, role = ? WHERE id = ?",
            (new_name, pin_hash, new_role, person_id),
        )
        row = user_row(conn, person_id)
    return public_user(row)


def remove_person(person_id: int, actor_id: int) -> None:
    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")  # the last-admin check and the delete happen together
        row = user_row(conn, person_id)
        if not row or (row["role"] not in VISIBLE_ROLES):
            raise ValueError("That person was not found.")
        if person_id == actor_id:
            raise ValueError("You can’t remove your own account while signed in.")
        if row["role"] == "admin":
            admins = conn.execute(
                "SELECT COUNT(*) c FROM users WHERE role = 'admin'"
            ).fetchone()["c"]
            if admins <= 1:
                raise ValueError("You need at least one admin.")
        conn.execute("DELETE FROM users WHERE id = ?", (person_id,))
        # Their private calendar link stops working, and their ID is never handed out again.
        conn.execute("DELETE FROM meta WHERE key = ?", (f"cal_token:{int(person_id)}",))
        _remember_user_id(conn, int(person_id))


_USER_ID_HIGH = "user_id_high"


def _remember_user_id(conn, uid: int) -> None:
    high = int(meta_get(conn, _USER_ID_HIGH, 0) or 0)
    if uid > high:
        meta_set(conn, _USER_ID_HIGH, str(uid))


def next_user_id(conn) -> int:
    """A person ID that has never been used, so a removed person's sign-in or ratings
    can never pass to someone added later."""
    top = conn.execute("SELECT COALESCE(MAX(id), 0) m FROM users").fetchone()["m"] or 0
    high = int(meta_get(conn, _USER_ID_HIGH, 0) or 0)
    uid = max(int(top), high) + 1
    _remember_user_id(conn, uid)
    return uid


def _show_meta_from_tvmaze(tv, tvmaze_id: int) -> dict:
    data = tv.show(int(tvmaze_id)) if tv else None
    if not data:
        return {"title": f"TVmaze #{int(tvmaze_id)}", "network": "", "show_id": None}
    net = data.get("network") or {}
    web = data.get("webChannel") or {}
    channel = (net.get("name") if isinstance(net, dict) else "") or (
        web.get("name") if isinstance(web, dict) else ""
    )
    with db() as conn:
        local = conn.execute(
            "SELECT id FROM shows WHERE tvmaze_id = ?", (int(tvmaze_id),)
        ).fetchone()
    return {
        "title": data.get("name") or f"TVmaze #{int(tvmaze_id)}",
        "network": channel or "",
        "show_id": local["id"] if local else None,
    }


def _dontcare_rows(conn, tvmaze_id: int, show_id=None) -> list:
    rows = conn.execute("SELECT * FROM dontcare WHERE tvmaze_id = ?", (int(tvmaze_id),)).fetchall()
    if show_id:
        rows += conn.execute("SELECT * FROM dontcare WHERE show_id = ? AND (tvmaze_id IS NULL OR tvmaze_id != ?)",
                             (int(show_id), int(tvmaze_id))).fetchall()
    return [dict(r) for r in rows]


def create_request(user_id: int, tvmaze_id: int, note: str, tv, cfg=None, auto: bool = False) -> dict:
    """A member asks for a show.

    With auto_track_requests on, the show is set to Tracked right away (and
    taken off Don't care); the request is stored as 'added' so the admin can
    review it and Untrack. Otherwise it waits as 'pending' for Approve/Decline.
    """
    tid = int(tvmaze_id)
    note = (note or "").strip()
    if len(note) > 280:
        raise ValueError("Keep the note under 280 characters.")
    with db() as conn:
        if _household_track(conn, tid):
            raise ValueError("That show is already being tracked, so it will show up in Need to find.")
    meta = _show_meta_from_tvmaze(tv, tid)
    now = now_local_str()
    if auto:
        with db() as conn:
            prev = _household_track(conn, tid)
            local = conn.execute("SELECT id FROM shows WHERE tvmaze_id = ?", (tid,)).fetchone()
            prev_dc = _dontcare_rows(conn, tid, local["id"] if local else None)
        show_id = R.add_tvmaze_show(cfg, tv, tid, household_uid(), track=True)
        with db() as conn:
            # Any older pending requests for this show are now added too.
            conn.execute(
                """UPDATE requests SET status = 'added', auto = 1, decided_at = ?, show_id = ?
                   WHERE tvmaze_id = ? AND status = 'pending'""",
                (now, show_id, tid),
            )
            old = conn.execute(
                """SELECT id FROM requests WHERE tvmaze_id = ? AND requested_by = ?
                   AND status IN ('declined', 'untracked') ORDER BY id DESC LIMIT 1""",
                (tid, user_id),
            ).fetchone()
            vals = (note, now, meta["title"], meta["network"], show_id, prev, json.dumps(prev_dc), now)
            if old:
                conn.execute(
                    """UPDATE requests SET note = ?, status = 'added', created_at = ?, title = ?, network = ?,
                       show_id = ?, prev_track = ?, prev_dontcare = ?, decided_at = ?, decided_by = NULL,
                       auto = 1, seen = 0 WHERE id = ?""",
                    vals + (old["id"],),
                )
                rid = old["id"]
            else:
                cur = conn.execute(
                    """INSERT INTO requests (note, status, created_at, title, network, show_id, prev_track,
                       prev_dontcare, decided_at, auto, seen, tvmaze_id, requested_by)
                       VALUES (?, 'added', ?, ?, ?, ?, ?, ?, ?, 1, 0, ?, ?)""",
                    vals + (tid, user_id),
                )
                rid = cur.lastrowid
            row = conn.execute("SELECT * FROM requests WHERE id = ?", (rid,)).fetchone()
            return request_public(conn, row)
    with db() as conn:
        existing = conn.execute(
            """SELECT * FROM requests
               WHERE tvmaze_id = ? AND requested_by = ? AND status = 'pending'""",
            (tid, user_id),
        ).fetchone()
        if existing:
            return request_public(conn, existing)
        # Re-open a declined request instead of stacking duplicates.
        declined = conn.execute(
            """SELECT * FROM requests
               WHERE tvmaze_id = ? AND requested_by = ? AND status IN ('declined', 'untracked')
               ORDER BY id DESC LIMIT 1""",
            (tid, user_id),
        ).fetchone()
        if declined:
            conn.execute(
                """UPDATE requests SET note = ?, status = 'pending', created_at = ?, seen = 0, auto = 0,
                   decided_by = NULL, decided_at = NULL, title = ?, network = ?, show_id = ?
                   WHERE id = ?""",
                (note, now, meta["title"], meta["network"], meta["show_id"], declined["id"]),
            )
            row = conn.execute("SELECT * FROM requests WHERE id = ?", (declined["id"],)).fetchone()
            return request_public(conn, row)
        cur = conn.execute(
            """INSERT INTO requests
               (tvmaze_id, show_id, title, network, requested_by, note, status, created_at, seen, auto)
               VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, 0, 0)""",
            (tid, meta["show_id"], meta["title"], meta["network"], user_id, note, now),
        )
        row = conn.execute("SELECT * FROM requests WHERE id = ?", (cur.lastrowid,)).fetchone()
        return request_public(conn, row)


def untrack_request(req_id: int, admin_id: int, cfg, tv, status: str = "untracked") -> dict:
    """Undo an auto-added request: put the show back the way it was before.

    status is 'untracked' (Untrack) or 'declined' (Decline). Applies to every
    added request for the same show.
    """
    with db() as conn:
        row = _get_request(conn, req_id)
        if row["status"] != "added":
            raise ValueError("That request isn’t currently added.")
        tid = row["tvmaze_id"]
        group = conn.execute(
            "SELECT * FROM requests WHERE tvmaze_id = ? AND status = 'added' ORDER BY id", (tid,)
        ).fetchall()
        prev_track = 0
        prev_dc = []
        for g in group:
            if g["prev_track"]:
                prev_track = 1
            try:
                prev_dc += json.loads(g["prev_dontcare"] or "[]")
            except ValueError:
                pass
        show_id = row["show_id"]
    if show_id and not prev_track:
        R.set_track(cfg, tv, int(show_id), False, household_uid())
    now = now_local_str()
    with db() as conn:
        for d in prev_dc:
            conn.execute(
                """INSERT OR REPLACE INTO dontcare (key, tvmaze_id, show_id, title, network, is_streaming, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (d.get("key"), d.get("tvmaze_id"), d.get("show_id"), d.get("title"), d.get("network"),
                 int(d.get("is_streaming") or 0), d.get("created_at") or now),
            )
        conn.execute(
            """UPDATE requests SET status = ?, decided_by = ?, decided_at = ?, seen = 1
               WHERE tvmaze_id = ? AND status = 'added'""",
            (status, admin_id, now, tid),
        )
        row = conn.execute("SELECT * FROM requests WHERE id = ?", (req_id,)).fetchone()
        return request_public(conn, row)


def readd_request(req_id: int, cfg, tv) -> dict:
    """Undo an Untrack/Decline on an auto-added request: track the show again."""
    with db() as conn:
        row = _get_request(conn, req_id)
        tid = int(row["tvmaze_id"])
        decided_at = row["decided_at"]
        prev = _household_track(conn, tid)
        local = conn.execute("SELECT id FROM shows WHERE tvmaze_id = ?", (tid,)).fetchone()
        prev_dc = _dontcare_rows(conn, tid, local["id"] if local else None)
    show_id = R.add_tvmaze_show(cfg, tv, tid, household_uid(), track=True)
    with db() as conn:
        conn.execute(
            """UPDATE requests SET status = 'added', decided_by = NULL, show_id = ?, prev_track = ?,
               prev_dontcare = ? WHERE tvmaze_id = ? AND auto = 1 AND status = ? AND decided_at IS ?""",
            (show_id, prev, json.dumps(prev_dc), tid, row["status"], decided_at),
        )
        conn.execute(
            "UPDATE requests SET status = 'added', decided_by = NULL, show_id = ? WHERE id = ?",
            (show_id, req_id),
        )
        row = conn.execute("SELECT * FROM requests WHERE id = ?", (req_id,)).fetchone()
        return request_public(conn, row)


def badge_count(auto: bool) -> int:
    """Admin tab badge: unseen requests when auto-tracking, pending ones otherwise."""
    with db() as conn:
        if auto:
            return (conn.execute("SELECT COUNT(*) c FROM requests WHERE seen = 0").fetchone()["c"]
                    + conn.execute("SELECT COUNT(*) c FROM movie_requests WHERE seen = 0").fetchone()["c"])
        return (conn.execute("SELECT COUNT(*) c FROM requests WHERE status = 'pending'").fetchone()["c"]
                + conn.execute("SELECT COUNT(*) c FROM movie_requests WHERE status = 'pending'").fetchone()["c"])


def mark_seen() -> None:
    with db() as conn:
        conn.execute("UPDATE requests SET seen = 1 WHERE seen = 0")
        conn.execute("UPDATE movie_requests SET seen = 1 WHERE seen = 0")


def my_shows(user_id: int, days: int = 14) -> dict:
    """A member's view: the shows (and movies) they asked for, where each
    stands, and episodes of those shows added to Plex in the last two weeks."""
    import time
    from .util import fmt_code
    cutoff = int(time.time()) - days * 86400
    out = {"shows": [], "movies": [], "days": days}
    with db() as conn:
        hid = household_uid(conn)
        seen = set()
        for r in conn.execute("SELECT * FROM requests WHERE requested_by = ? ORDER BY id DESC", (user_id,)):
            key = r["tvmaze_id"] or ("r%d" % r["id"])
            if key in seen:
                continue
            seen.add(key)
            pub = request_public(conn, r)
            sid = pub.get("show_id")
            show = conn.execute("SELECT * FROM shows WHERE id = ?", (sid,)).fetchone() if sid else None
            tracked = False
            recent, missing, next_code, next_air, owned_n = [], 0, "", "", 0
            if show:
                pk = conn.execute("SELECT track FROM picks WHERE user_id = ? AND show_id = ?", (hid, sid)).fetchone()
                tracked = bool(pk and pk["track"])
                missing = conn.execute("SELECT COUNT(*) c FROM wanted WHERE show_id = ?", (sid,)).fetchone()["c"]
                owned_n = conn.execute("SELECT COUNT(*) c FROM owned WHERE show_id = ? AND season NOT IN (0, '0')",
                                       (sid,)).fetchone()["c"]
                if show["next_season"] is not None and show["next_episode"] is not None:
                    next_code = fmt_code(show["next_season"], show["next_episode"])
                    next_air = show["next_airdate"] or ""
                for e in conn.execute(
                    """SELECT season, episode, title, added_at FROM owned
                       WHERE show_id = ? AND added_at >= ? ORDER BY added_at DESC, season DESC, episode DESC LIMIT 200""",
                    (sid, cutoff),
                ):
                    if e["season"] is None or e["episode"] is None:
                        continue
                    recent.append({
                        "code": fmt_code(e["season"], e["episode"]), "season": e["season"], "episode": e["episode"],
                        "name": e["title"] or "",
                        "added": time.strftime("%Y-%m-%d", time.localtime(int(e["added_at"]))),
                    })
            pub.update({"tracked": tracked, "missing_count": missing, "owned_count": owned_n,
                        "next_code": next_code, "next_airdate": next_air, "recent": recent})
            out["shows"].append(pub)
        from . import movies as M
        out["movies"] = M.list_requests({"id": user_id, "role": "member"})
    return out


def request_public(conn, row) -> dict:
    if not row:
        return {}
    who = conn.execute("SELECT name FROM users WHERE id = ?", (row["requested_by"],)).fetchone()
    dec = None
    if row["decided_by"]:
        drow = conn.execute("SELECT name FROM users WHERE id = ?", (row["decided_by"],)).fetchone()
        dec = drow["name"] if drow else None
    show_id = row["show_id"]
    in_plex = False
    network = row["network"] or ""
    title = row["title"]
    if show_id:
        s = conn.execute("SELECT in_plex, network, title, thumb FROM shows WHERE id = ?", (show_id,)).fetchone()
        if s:
            in_plex = bool(s["in_plex"])
            network = network or (s["network"] or "")
            title = s["title"] or title
    elif row["tvmaze_id"]:
        s = conn.execute(
            "SELECT id, in_plex, network, title FROM shows WHERE tvmaze_id = ?",
            (row["tvmaze_id"],),
        ).fetchone()
        if s:
            show_id = s["id"]
            in_plex = bool(s["in_plex"])
            network = network or (s["network"] or "")
            title = s["title"] or title
    ids = {"tvdb_id": None, "tmdb_id": None}
    if show_id:
        x = conn.execute("SELECT tvdb_id, tmdb_id FROM shows WHERE id = ?", (show_id,)).fetchone()
        if x:
            for k in ids:
                v = str(x[k] or "").strip()
                ids[k] = int(v) if v.isdigit() and int(v) > 0 else None
    progress = request_progress(conn, show_id, in_plex)
    tvstatus = ""
    if show_id:
        st = conn.execute("SELECT tvmaze_status FROM shows WHERE id = ?", (show_id,)).fetchone()
        tvstatus = (st["tvmaze_status"] or "") if st else ""
    poster = False
    if show_id and (POSTER_DIR / f"{show_id}.jpg").exists():
        poster = True
    return {
        "id": row["id"],
        "tvmaze_id": row["tvmaze_id"],
        "tvdb_id": ids["tvdb_id"], "tmdb_id": ids["tmdb_id"],
        "show_id": show_id,
        "title": title,
        "network": network,
        "note": row["note"] or "",
        "status": row["status"],
        "created_at": row["created_at"] or "",
        "decided_at": row["decided_at"] or "",
        "requested_by": row["requested_by"],
        "requested_by_name": who["name"] if who else "(removed person)",
        "decided_by_name": dec,
        "in_plex": in_plex,
        "has_poster": poster or bool(row["tvmaze_id"]),
        "auto": bool(row["auto"]) if "auto" in row.keys() else False,
        "seen": bool(row["seen"]) if "seen" in row.keys() else True,
        "progress": progress,
        "tvmaze_status": tvstatus,
    }


def request_progress(conn, show_id, in_plex: bool) -> dict:
    """Where a requested show stands for the requester: Missing / Downloading / Stalled / In Plex."""
    out = {"state": "", "missing": 0, "downloading": 0, "stalled": 0, "downloaded": 0, "in_plex": bool(in_plex)}
    if not show_id:
        return out
    for w in conn.execute("SELECT downloaded, qstate FROM wanted WHERE show_id = ?", (show_id,)):
        if w["downloaded"]:
            out["downloaded"] += 1
        elif (w["qstate"] or "") == "stalled":
            out["stalled"] += 1
        elif (w["qstate"] or "") == "downloading":
            out["downloading"] += 1
        else:
            out["missing"] += 1
    # Worst first: anything stuck is what the requester most wants to know about.
    if out["stalled"]:
        out["state"] = "stalled"
    elif out["missing"]:
        out["state"] = "missing"
    elif out["downloading"]:
        out["state"] = "downloading"
    elif out["downloaded"]:
        out["state"] = "downloaded"
    elif in_plex:
        out["state"] = "in_plex"
    return out


def list_requests(viewer_id: int, role: str, status: str = "") -> list:
    status = (status or "").strip().lower()
    q = "SELECT * FROM requests"
    args = []
    clauses = []
    if role != "admin":
        clauses.append("requested_by = ?")
        args.append(viewer_id)
    if status in ("pending", "approved", "declined", "added", "untracked"):
        clauses.append("status = ?")
        args.append(status)
    if clauses:
        q += " WHERE " + " AND ".join(clauses)
    q += " ORDER BY id DESC"
    with db() as conn:
        return [request_public(conn, r) for r in conn.execute(q, args)]


def pending_count() -> int:
    with db() as conn:
        return conn.execute(
            "SELECT COUNT(*) c FROM requests WHERE status = 'pending'"
        ).fetchone()["c"]


def my_request_states(user_id: int) -> dict:
    """Map tvmaze_id -> latest status for this member."""
    out = {}
    with db() as conn:
        rows = conn.execute(
            """SELECT tvmaze_id, status, id FROM requests
               WHERE requested_by = ? ORDER BY id DESC""",
            (user_id,),
        )
        for r in rows:
            tid = str(r["tvmaze_id"])
            if tid not in out:
                out[tid] = {"status": r["status"], "id": r["id"]}
    return out


def _get_request(conn, req_id: int):
    row = conn.execute("SELECT * FROM requests WHERE id = ?", (req_id,)).fetchone()
    if not row:
        raise ValueError("That request was not found.")
    return row


def _household_track(conn, tvmaze_id: int):
    row = conn.execute(
        """SELECT p.track FROM shows s JOIN picks p ON p.show_id = s.id AND p.user_id = ?
           WHERE s.tvmaze_id = ?""",
        (household_uid(conn), int(tvmaze_id)),
    ).fetchone()
    return int(row["track"]) if row and row["track"] is not None else 0


def approve_request(req_id: int, admin_id: int, cfg, tv) -> dict:
    """Approve one request (and any other pending ones for the same show).

    Approving sets the show to Tracked so it flows into Need to find.
    """
    with db() as conn:
        row = _get_request(conn, req_id)
        if not row["tvmaze_id"]:
            raise ValueError("That request has no TVmaze show attached.")
        tid = int(row["tvmaze_id"])
        prev = _household_track(conn, tid)
        # Tracking clears "Don't care" marks (by TVmaze ID or by the local show it matches);
        # compare before and after so Undo can put back exactly what was cleared.
        before = {r["key"]: dict(r) for r in conn.execute("SELECT * FROM dontcare")}
    show_id = R.add_tvmaze_show(cfg, tv, tid, household_uid(), track=True)
    now = now_local_str()
    with db() as conn:
        after = {r["key"] for r in conn.execute("SELECT key FROM dontcare")}
        # Only this show's marks (by its TVmaze ID or its local show): another admin may have
        # cleared an unrelated mark meanwhile, and Undo must not bring that one back.
        mine_ids = {int(r["id"]) for r in conn.execute("SELECT id FROM shows WHERE tvmaze_id = ?", (tid,))}
        if show_id:
            mine_ids.add(int(show_id))
        dc = [v for k, v in before.items() if k not in after
              and ((v.get("tvmaze_id") is not None and int(v["tvmaze_id"]) == tid)
                   or (v.get("show_id") is not None and int(v["show_id"]) in mine_ids))]
        if dc and not prev:
            meta_set(conn, f"req_dontcare:{tid}:{now}", json.dumps(dc))
        conn.execute(
            """UPDATE requests SET status = 'approved', decided_by = ?, decided_at = ?, show_id = ?,
               prev_track = ? WHERE tvmaze_id = ? AND (status = 'pending' OR id = ?)""",
            (admin_id, now, show_id, prev, tid, req_id),
        )
        row = conn.execute("SELECT * FROM requests WHERE id = ?", (req_id,)).fetchone()
        return request_public(conn, row)


def decline_request(req_id: int, admin_id: int) -> dict:
    """Decline this request and any other pending ones for the same show."""
    with db() as conn:
        row = _get_request(conn, req_id)
        now = now_local_str()
        if row["tvmaze_id"]:
            conn.execute(
                """UPDATE requests SET status = 'declined', decided_by = ?, decided_at = ?
                   WHERE tvmaze_id = ? AND (status = 'pending' OR id = ?)""",
                (admin_id, now, int(row["tvmaze_id"]), req_id),
            )
        else:
            conn.execute(
                "UPDATE requests SET status = 'declined', decided_by = ?, decided_at = ? WHERE id = ?",
                (admin_id, now, req_id),
            )
        row = conn.execute("SELECT * FROM requests WHERE id = ?", (req_id,)).fetchone()
        return request_public(conn, row)


def undo_request(req_id: int, cfg=None, tv=None) -> dict:
    """Put a decided request (and its siblings decided at the same time) back to pending.

    Undoing an approval untracks the show again only if it was not tracked
    before the approval (and puts back a "Don't care" mark it cleared). The
    untrack happens first, so if it fails the request is unchanged and Undo
    can simply be tried again.
    """
    with db() as conn:
        row = _get_request(conn, req_id)
        was_approved = row["status"] == "approved"
        prev = row["prev_track"] if "prev_track" in row.keys() else None
        tid = row["tvmaze_id"]
        show_id = row["show_id"]
        still_approved = 0
        if tid:
            # Approved requests for this show that this undo leaves approved.
            still_approved = conn.execute(
                """SELECT COUNT(*) c FROM requests WHERE tvmaze_id = ? AND status = 'approved' AND id != ?
                   AND NOT (decided_at IS ? AND ? IS NOT NULL)""",
                (int(tid), req_id, row["decided_at"], row["decided_at"]),
            ).fetchone()["c"]
        dc_key = f"req_dontcare:{int(tid)}:{row['decided_at']}" if tid and row["decided_at"] else ""
        dc_rows = json.loads(meta_get(conn, dc_key, "") or "[]") if dc_key else []
    if was_approved and not prev and show_id and not still_approved and cfg is not None:
        R.set_track(cfg, tv, int(show_id), False, household_uid())
        if dc_rows:
            with db() as conn:
                conn.execute("BEGIN IMMEDIATE")
                pick = conn.execute("SELECT track FROM picks WHERE user_id = ? AND show_id = ?",
                                    (household_uid(conn), int(show_id))).fetchone()
                if pick and pick["track"]:
                    dc_rows = []   # someone tracked it again in the meantime: their choice wins
                for d in dc_rows:
                    cols = [c for c in ("key", "tvmaze_id", "show_id", "title", "network", "is_streaming", "created_at") if c in d]
                    conn.execute(f"INSERT OR REPLACE INTO dontcare ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                                 [d[c] for c in cols])
    with db() as conn:
        if tid and row["decided_at"]:
            conn.execute(
                """UPDATE requests SET status = 'pending', decided_by = NULL, decided_at = NULL, prev_track = NULL
                   WHERE tvmaze_id = ? AND status = ? AND decided_at = ?""",
                (int(tid), row["status"], row["decided_at"]),
            )
        # Only if it still holds the decision being undone: a newer decision made while the
        # library was being changed (say, a Decline) stays.
        conn.execute(
            """UPDATE requests SET status = 'pending', decided_by = NULL, decided_at = NULL, prev_track = NULL
               WHERE id = ? AND status = ? AND decided_at IS ?""",
            (req_id, row["status"], row["decided_at"]),
        )
        if dc_key:
            conn.execute("DELETE FROM meta WHERE key = ?", (dc_key,))
        row = conn.execute("SELECT * FROM requests WHERE id = ?", (req_id,)).fetchone()
        out = request_public(conn, row)
    return out
