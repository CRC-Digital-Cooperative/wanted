"""Watch planner: single sessions, "plan to finish" schedules, and an .ics calendar feed.

All local. The calendar feed is served by this app at /cal/<token>.ics (a private, random
per-person token) so a phone's own calendar can remind people; nothing is sent anywhere.
"""
from __future__ import annotations

import hmac
import json
import re
import secrets
import time
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from .db import db, meta_get, meta_set

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover - Python < 3.9
    ZoneInfo = None

MAX_SESSION_MIN = 600
DAY_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
PRESETS = {"weeknights": [0, 1, 2, 3, 4], "weekends": [5, 6], "everyday": [0, 1, 2, 3, 4, 5, 6]}


def tzinfo(cfg):
    name = getattr(cfg, "timezone", "") or "America/Chicago"
    try:
        return ZoneInfo(name) if ZoneInfo else timezone.utc
    except Exception:
        return timezone.utc


def parse_hm(s: str) -> tuple:
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", str(s or ""))
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        raise ValueError("Use a time like 20:00.")
    return int(m.group(1)), int(m.group(2))


def parse_local(s: str, tz) -> datetime:
    """'2026-11-30T20:00' in the app's time zone -> aware datetime."""
    m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})[T ](\d{1,2}):(\d{2})", str(s or "").strip())
    if not m:
        raise ValueError("Pick a day and time.")
    y, mo, d, h, mi = (int(x) for x in m.groups())
    return datetime(y, mo, d, h, mi, tzinfo=tz)


def schedule_series(episodes: list, days: list, start_hm: str, end_hm: str, from_dt: datetime,
                    max_sessions: int = 400, busy: Optional[list] = None) -> list:
    """Spread episodes over sessions on the chosen weekdays (0 = Monday) between start and end.

    episodes: [{"season", "episode", "minutes", ...}] in watch order. from_dt: aware "now" in the
    app's time zone; a slot that already started today is skipped. Each session fills the window;
    an episode longer than the window gets a session of its own. Evenings that overlap a `busy`
    (start_ts, end_ts) plan are skipped. Returns
    [{"start": datetime, "minutes": int, "episodes": [eps]}].
    """
    days = sorted({int(d) for d in days if 0 <= int(d) <= 6})
    if not days:
        raise ValueError("Pick at least one day.")
    sh, sm = parse_hm(start_hm)
    eh, em = parse_hm(end_hm)
    window = (eh * 60 + em) - (sh * 60 + sm)
    if window <= 0:
        window += 24 * 60
    tz = from_dt.tzinfo
    d = from_dt.date()
    out, i, guard = [], 0, 0
    cap = min(window, MAX_SESSION_MIN)   # a saved session can't be longer than this
    while i < len(episodes) and len(out) < max_sessions and guard < 3700:
        guard += 1
        start = datetime(d.year, d.month, d.day, sh, sm, tzinfo=tz)
        st_ts = start.timestamp()
        if d.weekday() in days and start > from_dt:
            used, chunk, j = 0, [], i
            while j < len(episodes):
                m = int(episodes[j].get("minutes") or 0) or 30
                if chunk and used + m > cap:
                    break
                chunk.append(episodes[j])
                used += m
                j += 1
            # Check the session's real length (a long episode can run past the window).
            saved = max(5, min(MAX_SESSION_MIN, used))   # the length that gets saved (and previewed)
            end_ts = st_ts + saved * 60
            if not any(b0 < end_ts and b1 > st_ts for b0, b1 in (busy or [])):
                out.append({"start": start, "minutes": saved, "episodes": chunk})
                i = j
        d += timedelta(days=1)
    return out


def planned_count(plan: list) -> int:
    """How many episodes a schedule_series() result covers (less than asked when it hit a limit)."""
    return sum(len(s["episodes"]) for s in plan)


def describe_rule(days: list, start_hm: str, end_hm: str) -> str:
    ds = sorted(set(int(x) for x in days))
    name = {tuple(v): k for k, v in PRESETS.items()}.get(tuple(ds))
    label = {"weeknights": "Weeknights", "weekends": "Weekends", "everyday": "Every day"}.get(name) or ", ".join(DAY_NAMES[x] for x in ds)
    return f"{label} {fmt_time(*parse_hm(start_hm))}–{fmt_time(*parse_hm(end_hm))}"


def fmt_time(h: int, m: int) -> str:
    ap = "AM" if h < 12 else "PM"
    hh = h % 12 or 12
    return f"{hh}:{m:02d} {ap}" if m else f"{hh} {ap}"


def when_label(ts: int, tz, now: Optional[float] = None) -> str:
    """'Tonight 8:00 PM', 'Tomorrow 7:30 PM', 'Sat Dec 5, 8:00 PM'."""
    now = time.time() if now is None else now
    dt = datetime.fromtimestamp(ts, tz)
    today = datetime.fromtimestamp(now, tz).date()
    t = f"{dt.hour % 12 or 12}:{dt.minute:02d} {'AM' if dt.hour < 12 else 'PM'}"
    if dt.date() == today:
        return ("Tonight " if dt.hour >= 17 else "Today ") + t
    if dt.date() == today + timedelta(days=1):
        return "Tomorrow " + t
    return f"{DAY_NAMES[dt.weekday()]} {dt.strftime('%b')} {dt.day}, {t}"


# ---------------------------------------------------------------------------
# storage
# ---------------------------------------------------------------------------
def _ids(user_ids) -> str:
    ids = sorted({int(u) for u in user_ids})
    if not ids:
        raise ValueError("Pick who’s watching.")
    return "," + ",".join(str(i) for i in ids) + ","


def add_session(kind: str, ref: str, title: str, detail: str, user_ids: list, start_ts: int, minutes: int,
                created_by: int, series_id: Optional[int] = None, conn=None) -> int:
    if kind not in ("show", "movie"):
        raise ValueError("Pick a show or movie.")
    minutes = int(minutes)
    if not 5 <= minutes <= MAX_SESSION_MIN:
        raise ValueError("Pick a length between 5 minutes and 10 hours.")
    args = (series_id, kind, str(ref)[:80], str(title)[:200], str(detail or "")[:300], _ids(user_ids), int(start_ts),
            minutes, created_by, int(time.time()))
    sql = ("INSERT INTO plan_sessions (series_id, kind, ref, title, detail, user_ids, start_ts, minutes, created_by, created_at)"
           " VALUES (?,?,?,?,?,?,?,?,?,?)")
    if conn is not None:
        return conn.execute(sql, args).lastrowid
    with db() as c:
        return c.execute(sql, args).lastrowid


def add_series(show_id: int, title: str, user_ids: list, rule: dict, sessions: list, created_by: int) -> dict:
    from .watchprog import fmt_minutes, range_label
    with db() as conn:
        sid = conn.execute("INSERT INTO plan_series (show_id, title, user_ids, rule, created_by, created_at) VALUES (?,?,?,?,?,?)",
                           (int(show_id), title, _ids(user_ids), json.dumps(rule), created_by, int(time.time()))).lastrowid
        for s in sessions:
            eps = s["episodes"]
            detail = f"{range_label(eps)} · {len(eps)} episode{'s' if len(eps) != 1 else ''}, {fmt_minutes(s['minutes'])}"
            add_session("show", str(show_id), title, detail, user_ids, int(s["start"].timestamp()),
                        max(5, min(MAX_SESSION_MIN, s["minutes"])), created_by, sid, conn=conn)
    return {"series_id": sid, "sessions": len(sessions)}


def _row(r) -> dict:
    return {"id": r["id"], "series_id": r["series_id"], "kind": r["kind"], "ref": r["ref"], "title": r["title"],
            "detail": r["detail"] or "", "user_ids": [int(x) for x in r["user_ids"].strip(",").split(",") if x],
            "start_ts": r["start_ts"], "minutes": r["minutes"], "done": bool(r["done"])}


def sessions_for(user_ids: list, since: Optional[float] = None, limit: Optional[int] = 300) -> list:
    """Sessions that include any of these people, from `since` (default: 3 hours ago).
    limit=None returns all of them (for clash checks)."""
    since = (time.time() - 3 * 3600) if since is None else since
    if not user_ids:
        return []
    cond = " OR ".join("user_ids LIKE ?" for _ in user_ids)
    with db() as conn:
        rows = conn.execute(f"SELECT * FROM plan_sessions WHERE start_ts + minutes * 60 >= ? AND ({cond}) "
                            "ORDER BY start_ts LIMIT ?", [int(since)] + [f"%,{int(u)},%" for u in user_ids]
                            + [-1 if limit is None else int(limit)]).fetchall()
    return [_row(r) for r in rows]


def delete_session(sid: int, user_id: int, admin: bool = False) -> None:
    with db() as conn:
        r = conn.execute("SELECT user_ids, created_by FROM plan_sessions WHERE id = ?", (int(sid),)).fetchone()
        if not r:
            return
        if not admin and r["created_by"] != user_id and f",{int(user_id)}," not in r["user_ids"]:
            raise PermissionError("That plan belongs to someone else.")
        conn.execute("DELETE FROM plan_sessions WHERE id = ?", (int(sid),))


def delete_series(series_id: int, user_id: int, admin: bool = False) -> None:
    with db() as conn:
        r = conn.execute("SELECT user_ids, created_by FROM plan_series WHERE id = ?", (int(series_id),)).fetchone()
        if not r:
            return
        if not admin and r["created_by"] != user_id and f",{int(user_id)}," not in r["user_ids"]:
            raise PermissionError("That plan belongs to someone else.")
        conn.execute("DELETE FROM plan_sessions WHERE series_id = ? AND start_ts > ?", (int(series_id), int(time.time())))
        conn.execute("DELETE FROM plan_series WHERE id = ?", (int(series_id),))


# ---------------------------------------------------------------------------
# calendar (.ics) — RFC 5545
# ---------------------------------------------------------------------------
def _esc(s: str) -> str:
    return str(s or "").replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\r", "").replace("\n", "\\n")


def _fold(line: str) -> str:
    """Lines longer than 75 octets continue on the next line after a space."""
    b = line.encode("utf-8")
    if len(b) <= 75:
        return line
    parts, cur = [], b""
    for ch in line:
        e = ch.encode("utf-8")
        if len(cur) + len(e) > (75 if not parts else 74):
            parts.append(cur.decode("utf-8"))
            cur = b""
        cur += e
    parts.append(cur.decode("utf-8"))
    return "\r\n ".join(parts)


def _utc(ts: int) -> str:
    return datetime.fromtimestamp(int(ts), timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def ics(sessions: list, names: dict, cal_name: str = "Wanted watch plan", now: Optional[float] = None,
        alarm_minutes: int = 15) -> str:
    now = time.time() if now is None else now
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Wanted//Watch planner//EN", "CALSCALE:GREGORIAN",
             "METHOD:PUBLISH", f"X-WR-CALNAME:{_esc(cal_name)}", "REFRESH-INTERVAL;VALUE=DURATION:PT1H",
             "X-PUBLISHED-TTL:PT1H"]
    for s in sessions:
        who = ", ".join(names.get(u, "") for u in s["user_ids"] if names.get(u))
        summary = f"Watch: {s['title']}" + (f" ({s['detail'].split(' · ')[0]})" if s["kind"] == "show" and s["detail"] else "")
        desc = "\n".join(x for x in (s["detail"], f"Watching: {who}" if who else "", "Planned in Wanted.") if x)
        lines += ["BEGIN:VEVENT", f"UID:wanted-plan-{int(s['id'])}@wanted.local", f"DTSTAMP:{_utc(now)}",
                  f"DTSTART:{_utc(s['start_ts'])}", f"DTEND:{_utc(s['start_ts'] + int(s['minutes']) * 60)}",
                  f"SUMMARY:{_esc(summary)}", f"DESCRIPTION:{_esc(desc)}"]
        if alarm_minutes:
            lines += ["BEGIN:VALARM", "ACTION:DISPLAY", f"DESCRIPTION:{_esc(summary)}",
                      f"TRIGGER:-PT{int(alarm_minutes)}M", "END:VALARM"]
        lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")
    return "\r\n".join(_fold(x) for x in lines) + "\r\n"


# ---------------------------------------------------------------------------
# private calendar tokens (one per person)
# ---------------------------------------------------------------------------
def cal_token(user_id: int, reset: bool = False) -> str:
    key = f"cal_token:{int(user_id)}"
    with db() as conn:
        if reset:
            tok = secrets.token_urlsafe(24)
            meta_set(conn, key, tok)
            return tok
        # Insert only if absent, then read back: two first requests at once get the same link.
        conn.execute("INSERT OR IGNORE INTO meta (key, value) VALUES (?, ?)", (key, secrets.token_urlsafe(24)))
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        tok = row["value"] if row else ""
        if not tok:   # an old empty value
            tok = secrets.token_urlsafe(24)
            meta_set(conn, key, tok)
    return tok


def user_for_token(token: str) -> Optional[int]:
    if not token or not re.fullmatch(r"[A-Za-z0-9_\-]{20,64}", token):
        return None
    with db() as conn:
        rows = conn.execute("SELECT key, value FROM meta WHERE key LIKE 'cal_token:%'").fetchall()
    for r in rows:
        if hmac.compare_digest(str(r["value"]), token):
            try:
                return int(r["key"].split(":", 1)[1])
            except ValueError:
                return None
    return None
