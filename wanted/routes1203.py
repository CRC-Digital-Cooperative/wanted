"""HTTP routes added in 2026.12.03: time/mood What to watch, planner, calendar feed, reminders
service worker, Still watching, and My streaming services / My list. Read-only to every server."""
from __future__ import annotations

import re
import time
from datetime import datetime

from . import foryou as FY
from . import planner as P
from . import streaming as ST
from . import tmdb as TM
from . import watchprog as WP
from .db import db

CAL_RE = re.compile(r"^/cal/([A-Za-z0-9_\-]{20,64})\.ics$")

SW_JS = """// Wanted reminders: shows notifications the page schedules. No push, no outside servers.
self.addEventListener('install', function (e) { self.skipWaiting(); });
self.addEventListener('activate', function (e) { e.waitUntil(self.clients.claim()); });
self.addEventListener('notificationclick', function (e) {
  e.notification.close();
  e.waitUntil(self.clients.matchAll({type: 'window', includeUncontrolled: true}).then(function (list) {
    for (var i = 0; i < list.length; i++) { if ('focus' in list[i]) { list[i].navigate('/?view=planner'); return list[i].focus(); } }
    return self.clients.openWindow('/?view=planner');
  }));
});
"""


def _members(user: dict, raw) -> list:
    valid = {p["id"] for p in FY.people(user)}
    if isinstance(raw, str):
        raw = raw.split(",")
    ids = []
    for x in raw or []:
        try:
            v = int(x)
        except (TypeError, ValueError):
            continue
        if v in valid and v not in ids:
            ids.append(v)
    return ids[:10] or [user["id"]]


def _names(user) -> dict:
    return {p["id"]: p["name"] for p in FY.people(user)}


def _session_view(s: dict, tz, names: dict, now: float) -> dict:
    dt = datetime.fromtimestamp(s["start_ts"], tz)
    return dict(s, when=P.when_label(s["start_ts"], tz, now), day=dt.strftime("%Y-%m-%d"),
                day_label=f"{P.DAY_NAMES[dt.weekday()]} {dt.strftime('%b')} {dt.day}",
                length=WP.fmt_minutes(s["minutes"]), who=[names.get(u, "") for u in s["user_ids"] if names.get(u)])


def _series_preview(cfg, members: list, show_id: int, days, start: str, end: str):
    tz = P.tzinfo(cfg)
    with db() as conn:
        ep_map = WP.show_episodes(conn, [show_id])
        prog = WP.member_progress(conn, members, ep_map)
        title = (WP.show_meta(conn).get(show_id) or {}).get("title") or ""
    eps = ep_map.get(show_id) or []
    i = WP.group_next(eps, prog, members, show_id)
    if i is None or not eps:
        raise ValueError("Nothing left to plan: everyone picked is caught up.")
    rest = eps[i:]
    busy = [(x["start_ts"], x["start_ts"] + x["minutes"] * 60)
            for x in P.sessions_for(members, since=time.time(), limit=None)]
    plan = P.schedule_series(rest, days, start, end, datetime.now(tz), busy=busy)
    return title, rest, plan


def handle_get(h, path: str, qs: dict) -> bool:
    cfg = h.cfg
    q = lambda k, d="": (qs.get(k) or [d])[0]

    m = CAL_RE.match(path)
    if m:
        # Private calendar feed for phone calendars: the random token is the only key. No login.
        uid = P.user_for_token(m.group(1))
        if not uid:
            h.send_empty(404)
            return True
        with db() as conn:
            names = {r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM users")}
        body = P.ics(P.sessions_for([uid], since=time.time() - 7 * 86400), names, "Wanted watch plan")
        h.send_bytes(body.encode("utf-8"), "text/calendar; charset=utf-8")
        return True

    if path == "/sw.js":
        h.send_bytes(SW_JS.encode("utf-8"), "application/javascript; charset=utf-8", cache="no-cache")
        return True

    if path == "/api/watch":
        user = h.require_user()
        members = _members(user, q("members"))
        kind = q("kind")
        from . import watchnext
        try:
            h.send_json(watchnext.what_to_watch(
                cfg, user, members, kind if kind in ("tv", "movie") else "", q("outside", "0") in ("1", "true"),
                minutes=q("time")[:4], mood=q("mood")[:12], streaming=q("streaming", "0") in ("1", "true")))
        except TM.TMDBAuthError as e:
            from .server import ApiError
            raise ApiError("bad_request", 400, str(e))
        return True

    if path == "/api/foryou" and ST.enabled(cfg):
        # Same as before, plus where each pick streams on the ticked services ("On Netflix").
        user = h.require_user()
        raw = q("members")
        members = [int(x) for x in raw.split(",") if x.strip().isdigit()][:10]
        kind = q("kind")
        try:
            api = TM.TMDB(cfg)
            res = FY.recommendations(cfg, user, members, kind if kind in ("tv", "movie") else "", api=api)
            for i, it in enumerate(res.get("items") or []):
                svc = ST.mine(cfg, ST.providers(cfg, api, it["kind"], it["tmdb_id"], cached_only=i >= 24))
                it["services"], it["where"] = svc, ST.on_label(svc)
        except TM.TMDBAuthError as e:
            from .server import ApiError
            raise ApiError("bad_request", 400, str(e))
        h.send_json(res)
        return True

    if path == "/api/planner":
        user = h.require_user()
        members = _members(user, q("members"))
        tz, now, names = P.tzinfo(cfg), time.time(), _names(user)
        days = int(getattr(cfg, "unfinished_days", 14) or 14)
        with db() as conn:
            ep_map = WP.show_episodes(conn)
            prog = WP.member_progress(conn, members, ep_map)
            WP.record_bumps(conn, members, days, now, ep_map, prog)
            still = WP.unfinished(conn, members, days, now, ep_map, prog)
            bumped = WP.bumped_list(conn, members, names)
            recap = [dict(WP.recap(conn, mm, ep_map, prog, now), name=names.get(mm, "")) for mm in members]
        sessions = [_session_view(s, tz, names, now) for s in P.sessions_for(members)]
        h.send_json({"sessions": sessions, "still_watching": still[:10], "still_more": max(0, len(still) - 10), "bumped": bumped, "recap": recap,
                     "members": members, "people": FY.people(user), "unfinished_days": days,
                     "feed_path": f"/cal/{P.cal_token(user['id'])}.ics", "now": int(now)})
        return True

    if path == "/api/planner.ics":
        user = h.require_user()
        members = _members(user, q("members"))
        body = P.ics(P.sessions_for(members, since=time.time() - 7 * 86400), _names(user))
        h.send_bytes(body.encode("utf-8"), "text/calendar; charset=utf-8", filename="wanted-plan.ics")
        return True

    if path == "/api/mylist":
        user = h.require_user()
        members = _members(user, q("members"))
        api = TM.TMDB(cfg) if TM.configured(cfg) else None
        h.send_json({"items": ST.my_list(cfg, members, api=api), "members": members, "people": FY.people(user),
                     "tmdb": TM.configured(cfg), "streaming": ST.enabled(cfg)})
        return True

    if path == "/api/mylist/search":
        h.require_user()
        api = TM.TMDB(cfg) if TM.configured(cfg) else None
        h.send_json({"results": ST.search(cfg, h.tv, api, q("q")[:80])})
        return True

    if path == "/api/mylist/episodes":
        user = h.require_user()
        members = _members(user, q("members"))
        mid = int(q("id", "0") or 0) if q("id", "0").isdigit() else 0
        with db() as conn:
            t = conn.execute("SELECT * FROM my_titles WHERE id = ?", (mid,)).fetchone()
            if not t:
                # A normal "it's gone" answer, so the page reloads its list instead of asking for a restart.
                from .server import ApiError
                raise ApiError("gone", 404, "That title was removed. Reloading the list.")
            rows = conn.execute("SELECT season, episode, title, airdate, airstamp, minutes FROM my_episodes WHERE my_id = ? "
                                "ORDER BY season, episode", (mid,)).fetchall()
            w = {}
            for r in conn.execute(f"SELECT user_id, season, episode FROM my_watched WHERE my_id = ? AND user_id IN "
                                  f"({','.join('?' * len(members))})", [mid] + members):
                w.setdefault((r["season"], r["episode"]), set()).add(r["user_id"])
        now = time.time()
        today = datetime.now(P.tzinfo(cfg)).strftime("%Y-%m-%d")
        eps = [{"season": r["season"], "episode": r["episode"], "label": WP.ep_label(r["season"], r["episode"]),
                "title": r["title"] or "", "airdate": r["airdate"] or "", "minutes": r["minutes"],
                "aired": bool((r["airstamp"] and r["airstamp"] <= now) or (not r["airstamp"] and r["airdate"] and r["airdate"] <= today)),
                "watched": all(mm in w.get((r["season"], r["episode"]), set()) for mm in members)} for r in rows]
        h.send_json({"id": mid, "title": t["title"], "kind": t["kind"], "episodes": eps, "members": members,
                     "watched": t["kind"] == "movie" and all(mm in w.get((0, 0), set()) for mm in members)})
        return True

    if path == "/api/streaming/providers":
        h.require_user()
        h.send_json({"providers": ST.catalog(cfg), "ticked": list(getattr(cfg, "streaming_services", []) or []),
                     "cable": bool(getattr(cfg, "streaming_cable", False)), "region": ST.region(cfg),
                     "tmdb": TM.configured(cfg)})
        return True
    return False


def handle_post(h, path: str, body: dict) -> bool:
    cfg = h.cfg

    if path == "/api/watch/snooze":
        user = h.require_user()
        WP.snooze(_members(user, body.get("members")), str(body.get("kind") or ""), str(body.get("ref") or ""),
                  days=max(1, min(14, int(body.get("days") or 3))))
        h.send_json({"ok": True})
        return True

    if path == "/api/unfinished":
        user = h.require_user()
        state = str(body.get("state") or "")
        WP.set_state(_members(user, body.get("members")), int(body.get("show_id") or 0), state,
                     days=7 if state == "snooze" else (30 if state == "keep" else 0))
        h.send_json({"ok": True})
        return True

    if path == "/api/plan":
        user = h.require_user()
        tz = P.tzinfo(cfg)
        if body.get("start_ts") not in (None, ""):
            # The page sends the exact moment picked on the device, so its time zone can't shift it.
            try:
                start = datetime.fromtimestamp(int(float(body["start_ts"])), tz)
            except (TypeError, ValueError, OverflowError, OSError):
                raise ValueError("Pick a day and time.")
        else:
            start = P.parse_local(str(body.get("start") or ""), tz)
        if start.timestamp() < time.time() - 3600:
            raise ValueError("That time has already passed.")
        members = _members(user, body.get("members"))
        sid = P.add_session(str(body.get("kind") or ""), str(body.get("ref") or ""), str(body.get("title") or "")[:200],
                            str(body.get("detail") or "")[:300], members, int(start.timestamp()),
                            int(body.get("minutes") or 0), user["id"])
        h.send_json({"ok": True, "id": sid, "when": P.when_label(int(start.timestamp()), tz)})
        return True

    if path == "/api/plan/series":
        user = h.require_user()
        members = _members(user, body.get("members"))
        show_id = int(body.get("show_id") or 0)
        days = body.get("days") or []
        if isinstance(days, str):
            days = P.PRESETS.get(days, [])
        start, end = str(body.get("start") or "20:00"), str(body.get("end") or "22:00")
        title, rest, plan = _series_preview(cfg, members, show_id, days, start, end)
        tz, now = P.tzinfo(cfg), time.time()
        finish = plan[-1]["start"] if plan else None
        if P.planned_count(plan) < len(rest):
            raise ValueError(f"That would take more than {len(plan)} sessions. Pick more days or a longer time.")
        out = {"ok": True, "title": title, "episodes": len(rest), "minutes": WP.total_minutes(rest),
               "sessions": [{"when": P.when_label(int(s["start"].timestamp()), tz, now), "count": len(s["episodes"]),
                             "range": WP.range_label(s["episodes"]), "length": WP.fmt_minutes(s["minutes"])} for s in plan[:60]],
               "session_count": len(plan), "rule": P.describe_rule(days, start, end),
               "finish": f"{P.DAY_NAMES[finish.weekday()]} {finish.strftime('%b')} {finish.day}" if finish else ""}
        if not body.get("preview"):
            out.update(P.add_series(show_id, title, members, {"days": sorted(set(int(d) for d in days)), "start": start, "end": end},
                                    plan, user["id"]))
        h.send_json(out)
        return True

    if path == "/api/plan/delete":
        user = h.require_user()
        admin = user["role"] == "admin"
        if body.get("series_id"):
            P.delete_series(int(body["series_id"]), user["id"], admin)
        else:
            P.delete_session(int(body.get("id") or 0), user["id"], admin)
        h.send_json({"ok": True})
        return True

    if path == "/api/cal/reset":
        user = h.require_user()
        h.send_json({"ok": True, "feed_path": f"/cal/{P.cal_token(user['id'], reset=True)}.ics"})
        return True

    if path == "/api/mylist/add":
        user = h.require_user()
        api = TM.TMDB(cfg) if TM.configured(cfg) else None
        mid = ST.add_title(cfg, h.tv, api, str(body.get("kind") or "show"), user["id"],
                           tmdb_id=body.get("tmdb_id"), tvmaze_id=body.get("tvmaze_id"))
        h.send_json({"ok": True, "id": mid})
        return True

    if path == "/api/mylist/remove":
        user = h.require_user()
        mid = int(body.get("id") or 0)
        with db() as conn:
            r = conn.execute("SELECT added_by FROM my_titles WHERE id = ?", (mid,)).fetchone()
        if r and user["role"] != "admin" and r["added_by"] != user["id"]:
            raise PermissionError("Only the person who added it (or an admin) can remove it.")
        ST.remove_title(mid)
        h.send_json({"ok": True})
        return True

    if path == "/api/mylist/mark":
        user = h.require_user()
        added = []
        n = ST.mark(_members(user, body.get("members")), int(body.get("id") or 0), int(body.get("season") or 0),
                    int(body.get("episode") or 0), watched=bool(body.get("watched", True)), through=bool(body.get("through")),
                    added_for=added)
        h.send_json({"ok": True, "changed": n, "added_for": sorted(added)})
        return True
    return False
