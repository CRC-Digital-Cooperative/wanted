"""TVmaze public API client. Lookups send only tvdb/imdb IDs (or a search query)."""
from __future__ import annotations

import json
import re
import ssl
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .db import CACHE_DIR
from .httputil import build_opener, http_json
from .util import UA


class TVmaze:
    def __init__(self, cfg):
        self.cfg = cfg
        self.opener = build_opener(cfg)
        self._lock = threading.Lock()
        self._last = 0.0

    def _wait(self):
        with self._lock:
            wait = self.cfg.tvmaze_delay - (time.time() - self._last)
            if wait > 0:
                time.sleep(wait)
            self._last = time.time()

    def _cache_path(self, name: str) -> Path:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        safe = re.sub(r"[^A-Za-z0-9._-]+", "_", name)
        return CACHE_DIR / f"{safe}.json"

    def _read_cache(self, name: str, ttl_hours=None):
        path = self._cache_path(name)
        if not path.exists():
            return None, False
        try:
            rec = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return None, False
        ttl = self.cfg.tvmaze_ttl_hours if ttl_hours is None else ttl_hours
        if isinstance(rec, dict) and "fetched_at" in rec:
            try:
                fetched = datetime.fromisoformat(rec["fetched_at"])
                if fetched.tzinfo is None:
                    fetched = fetched.replace(tzinfo=timezone.utc)
                fresh = datetime.now(timezone.utc) - fetched <= timedelta(hours=float(ttl))
                return rec.get("data"), fresh
            except Exception:
                return rec.get("data"), False
        # Bare TVmaze payload (e.g. a pre-seeded cache) is treated as stale.
        return rec, False

    def _write_cache(self, name: str, data):
        rec = {"fetched_at": datetime.now(timezone.utc).isoformat(), "data": data}
        self._cache_path(name).write_text(json.dumps(rec), encoding="utf-8")

    def get(self, url: str, timeout: int = 40, retries: int = 6):
        self._wait()
        headers = {"Accept": "application/json", "User-Agent": UA}
        return http_json(url, self.opener, headers, timeout=timeout, retries=retries)

    def lookup(self, imdb, tvdb):
        keys = []
        if imdb:
            keys.append(("imdb", str(imdb).replace("imdb://", "")))
        if tvdb:
            keys.append(("thetvdb", str(tvdb).replace("tvdb://", "")))
        cached_any = None
        for kind, val in keys:
            data, fresh = self._read_cache(f"show-{kind}-{val}")
            if data and fresh:
                return data
            if data:
                cached_any = data
        for kind, val in keys:
            safe = urllib.parse.quote(str(val), safe="")
            try:
                status, data = self.get(f"https://api.tvmaze.com/lookup/shows?{kind}={safe}")
            except Exception:
                data, status = None, 0
            self._write_cache(f"show-{kind}-{val}", data if status == 200 else None)
            if data:
                return data
        return cached_any

    def episodes(self, show_id: int):
        return self.episodes_checked(show_id)[0]

    def episodes_checked(self, show_id: int):
        """(episodes, ok). ok is False when TVmaze couldn't be read and nothing was cached,
        so an empty list means "unknown", not "this show has no episodes"."""
        name = f"episodes-{int(show_id)}"
        data, fresh = self._read_cache(name)
        if fresh and isinstance(data, list):
            return data, True
        try:
            status, fetched = self.get(f"https://api.tvmaze.com/shows/{int(show_id)}/episodes")
        except Exception:
            return (data, True) if isinstance(data, list) else ([], False)
        if status == 200 and isinstance(fetched, list):
            self._write_cache(name, fetched)
            return fetched, True
        if isinstance(data, list):
            return data, True
        return [], status == 404

    def seasons(self, show_id: int):
        """Season list (number, episodeOrder, premiereDate, endDate), cached."""
        name = f"seasons-{int(show_id)}"
        data, fresh = self._read_cache(name)
        if fresh and isinstance(data, list):
            return data
        try:
            status, fetched = self.get(f"https://api.tvmaze.com/shows/{int(show_id)}/seasons")
        except Exception:
            return data if isinstance(data, list) else []
        if status == 200 and isinstance(fetched, list):
            self._write_cache(name, fetched)
            return fetched
        return data if isinstance(data, list) else []

    def show(self, show_id: int, embed: str | None = None):
        suffix = f"-{embed}" if embed else ""
        name = f"show-id-{int(show_id)}{suffix}"
        data, fresh = self._read_cache(name)
        if fresh and data:
            return data
        url = f"https://api.tvmaze.com/shows/{int(show_id)}"
        if embed:
            url += "?embed=" + urllib.parse.quote(embed)
        try:
            status, fetched = self.get(url)
        except Exception:
            return data
        if status == 200 and fetched:
            self._write_cache(name, fetched)
            return fetched
        return data

    def search(self, query: str) -> list:
        """TVmaze name search. Quick to give up (a person is waiting on it) and cached a day."""
        q = urllib.parse.quote(query)
        name = "search-" + re.sub(r"[^a-z0-9]+", "-", query.lower())[:60]
        data, fresh = self._read_cache(name, 24)
        if not (fresh and isinstance(data, list)):
            try:
                status, fetched = self.get(f"https://api.tvmaze.com/search/shows?q={q}", timeout=8, retries=2)
            except Exception:
                status, fetched = 0, None
            if status == 200 and isinstance(fetched, list):
                data = fetched
                try:
                    self._write_cache(name, fetched)
                except Exception:
                    pass
            elif not isinstance(data, list):
                return []
        status = 200
        rows = []
        if status == 200 and isinstance(data, list):
            for hit in data[:12]:
                s = hit.get("show") or {}
                rows.append({
                    "tvmaze_id": s.get("id"),
                    "name": s.get("name"),
                    "status": s.get("status"),
                    "premiered": s.get("premiered") or "",
                    "year": (s.get("premiered") or "")[:4],
                    "network": _channel(s),
                    "is_streaming": _is_web_only(s),
                    "type": s.get("type") or "",
                    "image_url": _image(s),
                    "imdb": ((s.get("externals") or {}).get("imdb") or ""),
                    "tvdb": ((s.get("externals") or {}).get("thetvdb") or None),
                })
        return rows

    def search_loose(self, query: str, good: float = 0.75) -> list:
        """search(), but forgiving of one wrong or misspelled word. When nothing found is a
        close match for the whole query, it also tries the query with one word left out,
        then puts the closest titles first."""
        from .util import relaxed_queries, title_score
        start = time.time()
        rows = self.search(query)
        if not any(title_score(query, r.get("name") or "") >= good for r in rows):
            seen = {r.get("tvmaze_id") for r in rows}
            for q2 in relaxed_queries(query, limit=3):
                if time.time() - start > 12:   # TVmaze is slow right now: show what we have
                    break
                for r in self.search(q2):
                    if r.get("tvmaze_id") not in seen:
                        seen.add(r.get("tvmaze_id"))
                        rows.append(r)
                if any(title_score(query, r.get("name") or "") >= 0.6 for r in rows):
                    break
            rows.sort(key=lambda r: -title_score(query, r.get("name") or ""))
        return rows[:12]

    def _schedule_request(self, name, url, stale):
        """Fetch one schedule URL. Returns (list, error_or_None). Never caches a failure."""
        from .logutil import log_exception, log_warning
        try:
            status, fetched = self.get(url, timeout=12, retries=2)
        except Exception as e:
            log_exception("TVmaze schedule request failed", e)
            return (stale if isinstance(stale, list) else []), type(e).__name__
        if status == 200 and isinstance(fetched, list):
            self._write_cache(name, fetched)
            return fetched, None
        # A 404 for a given day/country means nothing is listed, not a hard failure.
        if status == 404:
            empty = []
            self._write_cache(name, empty)
            return empty, None
        log_warning("TVmaze schedule unexpected response (%s) for %s", status, name)
        return (stale if isinstance(stale, list) else []), f"HTTP {status}"

    def schedule(self, day, country: str = "US", force: bool = False):
        """Country broadcast schedule for one day. Request carries only date and country.

        Returns (episodes, error_or_None).
        """
        iso = day if isinstance(day, str) else day.isoformat()
        country = (country or "US").strip() or "US"
        name = f"schedule-{country}-{iso}"
        data, fresh = self._read_cache(name, ttl_hours=6)
        if not force and fresh and isinstance(data, list):
            return data, None
        url = (
            "https://api.tvmaze.com/schedule?country="
            + urllib.parse.quote(country)
            + "&date="
            + urllib.parse.quote(iso)
        )
        return self._schedule_request(name, url, data)

    def schedule_web(self, day, country: str = "US", force: bool = False):
        """Streaming / web schedule for one day. Request carries only date and country.

        Returns (episodes, error_or_None). If a country filter fails or is empty,
        retries once without country (some TVmaze web rows are global).
        """
        iso = day if isinstance(day, str) else day.isoformat()
        country = (country or "US").strip() or "US"
        name = f"schedule-web-{country}-{iso}"
        data, fresh = self._read_cache(name, ttl_hours=6)
        if not force and fresh and isinstance(data, list):
            if data:
                return data, None
            # A fresh but empty country list: use the fresh worldwide list, as the first call did.
            any_rows, any_fresh = self._read_cache(f"schedule-web-any-{iso}", ttl_hours=6)
            if any_fresh and isinstance(any_rows, list):
                return any_rows, None
        url = (
            "https://api.tvmaze.com/schedule/web?date="
            + urllib.parse.quote(iso)
            + "&country="
            + urllib.parse.quote(country)
        )
        rows, err = self._schedule_request(name, url, data)
        if rows:
            return rows, None
        # Fallback: some web premieres are omitted when country is set.
        any_name = f"schedule-web-any-{iso}"
        stale, any_fresh = self._read_cache(any_name, ttl_hours=6)
        if not force and any_fresh and isinstance(stale, list) and stale:
            return stale, None
        url_any = "https://api.tvmaze.com/schedule/web?date=" + urllib.parse.quote(iso)
        rows2, err2 = self._schedule_request(any_name, url_any, stale)
        if rows2:
            return rows2, None
        return (rows or rows2 or []), (err or err2)


    def schedule_web_all(self, day, country: str = "US", force: bool = False):
        """Every streaming premiere for one day, worldwide. TVmaze lists Netflix and other
        global services without a country, so a country-filtered request can miss them;
        callers filter by country themselves. Request carries only the date."""
        iso = day if isinstance(day, str) else day.isoformat()
        name = f"schedule-web-any-{iso}"
        data, fresh = self._read_cache(name, ttl_hours=6)
        if not force and fresh and isinstance(data, list):
            return data, None
        return self._schedule_request(name, "https://api.tvmaze.com/schedule/web?date=" + urllib.parse.quote(iso), data)


def _channel(s: dict) -> str:
    net = s.get("network") or {}
    web = s.get("webChannel") or {}
    return ((net.get("name") if isinstance(net, dict) else "") or (
        web.get("name") if isinstance(web, dict) else "") or "").strip()


def _is_web_only(s: dict) -> bool:
    net = s.get("network") or {}
    web = s.get("webChannel") or {}
    return bool(isinstance(web, dict) and web.get("name") and not (isinstance(net, dict) and net.get("name")))


def _image(s: dict) -> str:
    img = s.get("image") if isinstance(s.get("image"), dict) else {}
    return (img or {}).get("medium") or (img or {}).get("original") or ""
