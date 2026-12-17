"""Daily and interval auto-refresh, DST-aware. No cron required.

Times are computed with zoneinfo (America/Chicago by default). If the zone
database is missing, this computer's local time is used instead.
"""
from __future__ import annotations

import re
import threading
import time
import traceback
from datetime import datetime, timedelta, timezone
from typing import Optional

from .logutil import log_info, log_warning
from .db import db, meta_get

HHMM_RE = re.compile(r"^(\d{1,2}):(\d{2})$")
OFF_VALUES = frozenset({"", "off", "false", "no", "0", "disabled", "none"})
CENTRAL_ZONES = frozenset({"America/Chicago", "US/Central", "CST6CDT"})
CATCHUP_LEAD = timedelta(hours=1)  # skip catch-up if the next daily slot is this close
INTERVAL_SKIP_AFTER_DAILY = timedelta(hours=1)


class SchedState:
    def __init__(self):
        self.lock = threading.Lock()
        self.next_daily = None  # aware datetime or None
        self.next_interval = None
        self.last_daily_at = 0.0  # epoch seconds, completion of daily/catch-up
        self.tz_label = "CT"
        self.daily_on = False
        self.fallback = False
        self.started_at = 0.0

    def snapshot_label(self, cfg=None, now=None) -> str:
        """Human-readable next auto-refresh, or '' if none is scheduled."""
        nxt, label = next_auto(cfg, now=now) if cfg is not None else (None, "")
        return label


STATE = SchedState()


def parse_daily_refresh(value) -> Optional[tuple]:
    """Return (hour, minute) or None if daily refresh is off / invalid."""
    raw = str(value or "").strip().lower()
    if raw in OFF_VALUES:
        return None
    m = HHMM_RE.fullmatch(raw)
    if not m:
        return None
    hour, minute = int(m.group(1)), int(m.group(2))
    if hour > 23 or minute > 59:
        return None
    return hour, minute


_TZ_CACHE = {}


def resolve_tz(name: str):
    """Return (tzinfo, used_named_zone: bool). Cached; warns once on fallback."""
    name = (name or "").strip() or "America/Chicago"
    if name in _TZ_CACHE:
        return _TZ_CACHE[name]
    try:
        from zoneinfo import ZoneInfo
        result = (ZoneInfo(name), True)
    except Exception:
        log_warning(
            "Timezone %s is not available on this computer; the daily refresh will use local time instead.",
            name,
        )
        result = (datetime.now().astimezone().tzinfo, False)
    _TZ_CACHE[name] = result
    return result


def tz_abbrev(tz_name: str, used_named: bool, when: Optional[datetime] = None) -> str:
    if used_named and (tz_name or "").strip() in CENTRAL_ZONES:
        return "CT"
    if when is not None and when.tzname():
        return when.tzname()
    return "local"


def now_in_tz(tz, now=None) -> datetime:
    if now is None:
        return datetime.now(tz)
    if now.tzinfo is None:
        return now.replace(tzinfo=tz)
    return now.astimezone(tz)


def slot_on(day_local: datetime, hour: int, minute: int) -> datetime:
    """2:00 on a given civil date in that timezone.

    On the spring-forward day, 2:00 AM may not exist in America/Chicago; the
    resulting instant is the first valid time after 2:00 (3:00 AM CDT).
    """
    tz = day_local.tzinfo
    return datetime(
        day_local.year, day_local.month, day_local.day, hour, minute, 0, 0, tzinfo=tz
    )


def last_and_next_slot(now: datetime, hour: int, minute: int):
    today = slot_on(now, hour, minute)
    # Compare instants, not wall times: in the repeated hour after DST ends, the second
    # 01:10 comes after the first 01:30 even though it reads earlier.
    if now.timestamp() < today.timestamp():
        return slot_on(now - timedelta(days=1), hour, minute), today
    return today, slot_on(now + timedelta(days=1), hour, minute)


def format_when(dt: datetime, abbrev: str) -> str:
    hour = dt.strftime("%I").lstrip("0") or "12"
    stamp = dt.strftime("%a, %b ") + str(dt.day) + f", {hour}:{dt.strftime('%M %p')}"
    if abbrev:
        stamp += " " + abbrev
    return stamp


def last_refresh_dt(tz=None):
    """When the last refresh finished, as an aware datetime, or None."""
    with db() as conn:
        epoch = meta_get(conn, "last_refresh_epoch", "")
        raw = meta_get(conn, "last_refresh", "")
    if epoch:
        try:
            return datetime.fromtimestamp(float(epoch), tz=timezone.utc)
        except (TypeError, ValueError):
            pass
    if raw:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
            try:
                naive = datetime.strptime(raw, fmt)
                local = datetime.now().astimezone().tzinfo
                aware = naive.replace(tzinfo=local)
                return aware
            except ValueError:
                continue
    return None


def should_catch_up(hm, tz, now=None, last_done=None) -> bool:
    if not hm:
        return False
    now = now_in_tz(tz, now)
    last_s, next_s = last_and_next_slot(now, hm[0], hm[1])
    if next_s.timestamp() - now.timestamp() <= CATCHUP_LEAD.total_seconds():
        return False
    if last_done is None:
        return True
    if last_done.tzinfo is None:
        last_done = last_done.replace(tzinfo=tz)
    return last_done.timestamp() < last_s.timestamp()


def daily_already_done(hm, tz, now=None, last_done=None) -> bool:
    if not hm or last_done is None:
        return False
    now = now_in_tz(tz, now)
    last_s, _ = last_and_next_slot(now, hm[0], hm[1])
    if last_done.tzinfo is None:
        last_done = last_done.replace(tzinfo=tz)
    return last_done.timestamp() >= last_s.timestamp()


def next_auto(cfg, now=None):
    """Return (datetime or None, label)."""
    hm = parse_daily_refresh(getattr(cfg, "daily_refresh", ""))
    tz_name = getattr(cfg, "timezone", "") or "America/Chicago"
    tz, named = resolve_tz(tz_name)
    now = now_in_tz(tz, now)
    abbrev = tz_abbrev(tz_name, named, now)
    candidates = []
    if hm:
        _, nxt = last_and_next_slot(now, hm[0], hm[1])
        candidates.append(nxt)
    interval = float(getattr(cfg, "interval_hours", 0) or 0)
    if interval > 0:
        with STATE.lock:
            nxt_i = STATE.next_interval
        if nxt_i is None:
            nxt_i = now + timedelta(hours=interval)
        else:
            nxt_i = nxt_i.astimezone(tz) if nxt_i.tzinfo else nxt_i.replace(tzinfo=tz)
        # The worker skips an interval tick within an hour after a daily refresh *finished*;
        # show the same time here (nothing is pushed out when no daily refresh ran).
        with STATE.lock:
            last_daily = STATE.last_daily_at
        if hm and last_daily:
            bound = datetime.fromtimestamp(last_daily, tz=timezone.utc).astimezone(tz) + INTERVAL_SKIP_AFTER_DAILY
            if nxt_i.timestamp() < bound.timestamp():
                nxt_i = bound
        candidates.append(nxt_i)
    if not candidates:
        return None, ""
    nxt = min(candidates)
    return nxt, format_when(nxt, abbrev)


def schedule_fields(cfg, now=None) -> dict:
    nxt, label = next_auto(cfg, now=now)
    tz_name = getattr(cfg, "timezone", "") or "America/Chicago"
    tz, named = resolve_tz(tz_name)
    now = now_in_tz(tz, now)
    return {
        "next_auto_refresh": label,
        "next_auto_at": nxt.isoformat() if nxt else "",
        "schedule_tz": tz_abbrev(tz_name, named, now),
    }


def _run_refresh(cfg, tv, reason: str) -> bool:
    from . import refresh as R

    if R.STATE.running:
        log_info("Skipping %s refresh: a refresh is already running.", reason)
        return False
    if not R.REFRESH_LOCK.acquire(blocking=False):
        log_info("Skipping %s refresh: a refresh is already running.", reason)
        return False
    try:
        log_info("Starting %s refresh.", reason)
        R.run_refresh(cfg, tv)
        log_info("%s refresh finished.", reason.capitalize())
        if reason in ("daily", "catch-up"):
            with STATE.lock:
                STATE.last_daily_at = time.time()
        return True
    except Exception as e:
        log_warning("%s refresh failed: %s", reason.capitalize(), type(e).__name__)
        traceback.print_exc()
        return False
    finally:
        R.REFRESH_LOCK.release()


def _settings(cfg):
    raw = getattr(cfg, "daily_refresh", "")
    hm = parse_daily_refresh(raw)
    tz_name = getattr(cfg, "timezone", "") or "America/Chicago"
    tz, named = resolve_tz(tz_name)
    interval = float(getattr(cfg, "interval_hours", 0) or 0)
    return raw, hm, tz_name, tz, named, interval


def _announce(cfg):
    """Log the schedule and reset the shared state. Returns the settings."""
    raw, hm, tz_name, tz, named, interval = _settings(cfg)
    if (raw or "").strip() and hm is None and str(raw).strip().lower() not in OFF_VALUES:
        log_warning("Ignoring invalid daily_refresh %r (use HH:MM, or off).", raw)
    abbrev = tz_abbrev(tz_name, named, datetime.now(tz))
    with STATE.lock:
        STATE.daily_on = bool(hm)
        STATE.fallback = not named
        STATE.tz_label = abbrev
        STATE.next_interval = (
            datetime.now(tz) + timedelta(hours=interval) if interval > 0 else None
        )
        STATE.next_daily = last_and_next_slot(now_in_tz(tz), hm[0], hm[1])[1] if hm else None
    if hm:
        _, nxt = last_and_next_slot(now_in_tz(tz), hm[0], hm[1])
        log_info(
            "Daily refresh is on: every day at %02d:%02d %s (%s). Next: %s.",
            hm[0], hm[1], abbrev, tz_name if named else "local time",
            format_when(nxt, abbrev),
        )
    elif interval > 0:
        log_info("Automatic refresh every %s hours (no daily time is set).", interval)
    else:
        log_info("Automatic refresh is off.")
    if interval > 0 and hm:
        log_info(
            "Interval refresh is also on (%s hours); it will be skipped if a daily refresh ran in the last hour.",
            interval,
        )
    return raw, hm, tz_name, tz, named, interval, abbrev


def start_scheduler(cfg, tv, poll_seconds: float = 15.0):
    """Background thread: catch-up on startup, then daily + interval ticks.

    Settings are re-read on every wake, so changes saved in Settings apply
    without a restart. Nothing runs until a Plex token is set.
    """
    with STATE.lock:
        STATE.started_at = time.time()
    current = _announce(cfg)

    def loop():
        nonlocal current
        raw, hm, tz_name, tz, named, interval, abbrev = current
        last_slot_done = None
        last_done = last_refresh_dt(tz)
        start = now_in_tz(tz)   # one clock reading for every startup decision
        if not _media_ready(cfg):
            log_info("The media server isn't set up yet; automatic refresh waits until it is set in Settings.")
            if hm:
                last_slot_done = last_and_next_slot(start, hm[0], hm[1])[0]
        elif should_catch_up(hm, tz, now=start, last_done=last_done):
            last_s, _ = last_and_next_slot(start, hm[0], hm[1])
            log_info(
                "Catch-up refresh: the last refresh was before the %s slot.",
                format_when(last_s, abbrev),
            )
            if _run_refresh(cfg, tv, "catch-up"):
                last_slot_done = last_s
        elif hm and last_done and daily_already_done(hm, tz, now=start, last_done=last_done):
            last_s, _ = last_and_next_slot(start, hm[0], hm[1])
            last_slot_done = last_s
        elif hm:
            # Catch-up was skipped on purpose (the next daily run is close): don't let the
            # first tick run the missed slot early. The upcoming slot still runs.
            last_slot_done = last_and_next_slot(start, hm[0], hm[1])[0]

        while True:
            time.sleep(max(1.0, float(poll_seconds)))
            if _settings(cfg)[0::5] != (raw, interval) or _settings(cfg)[2] != tz_name:
                current = _announce(cfg)
                raw, hm, tz_name, tz, named, interval, abbrev = current
                # A new time only applies from its next slot (no surprise run now).
                last_slot_done = last_and_next_slot(now_in_tz(tz), hm[0], hm[1])[0] if hm else None
            if not _media_ready(cfg):
                continue
            now = now_in_tz(tz)
            if hm:
                last_s, next_s = last_and_next_slot(now, hm[0], hm[1])
                with STATE.lock:
                    STATE.next_daily = next_s
                if now.timestamp() >= last_s.timestamp() and last_slot_done != last_s:
                    last_done = last_refresh_dt(tz)
                    if last_done and last_done.timestamp() >= last_s.timestamp():
                        last_slot_done = last_s
                    else:
                        if _run_refresh(cfg, tv, "daily"):
                            last_slot_done = last_s
            if interval > 0:
                with STATE.lock:
                    due = STATE.next_interval
                if due is not None:
                    due = due.astimezone(tz) if due.tzinfo else due.replace(tzinfo=tz)
                if due is not None and now >= due:
                    last_daily = STATE.last_daily_at
                    if last_daily and (time.time() - last_daily) < INTERVAL_SKIP_AFTER_DAILY.total_seconds():
                        retry = datetime.fromtimestamp(
                            last_daily, tz=timezone.utc
                        ).astimezone(tz) + INTERVAL_SKIP_AFTER_DAILY
                        log_info(
                            "Skipping interval refresh: a daily refresh ran in the last hour. Next try %s.",
                            format_when(retry, abbrev),
                        )
                        with STATE.lock:
                            STATE.next_interval = retry
                    else:
                        if _run_refresh(cfg, tv, "interval"):
                            with STATE.lock:
                                STATE.next_interval = now_in_tz(tz) + timedelta(hours=interval)
                        # If it was skipped because a refresh is already running,
                        # leave next_interval as-is so we retry on the next wake.

    threading.Thread(target=loop, daemon=True, name="wanted-scheduler").start()


def _media_ready(cfg) -> bool:
    return cfg.media_ready() if hasattr(cfg, "media_ready") else bool(getattr(cfg, "plex_token", ""))
