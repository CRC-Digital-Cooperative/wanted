"""Optional TMDB client for movie collections.

Only used when a TMDB read token (v4, sent as a Bearer header) or v3 API key
is configured. Requests carry only TMDB/IMDb ids. The key is never logged,
cached, or written anywhere by this app. Responses are cached on disk.
"""
from __future__ import annotations

import json
import re
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from .httputil import build_opener
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from .db import DATA_DIR
from .util import UA

API = "https://api.themoviedb.org/3"
IMAGE_BASE = "https://image.tmdb.org/t/p/w185"
CACHE = DATA_DIR / "cache" / "tmdb"
POSTERS = DATA_DIR / "posters" / "tmdb"


class TMDBAuthError(RuntimeError):
    pass


def configured(cfg) -> bool:
    return bool(getattr(cfg, "tmdb_enabled", True) and (cfg.tmdb_read_token or cfg.tmdb_api_key))


class TMDB:
    def __init__(self, cfg, min_interval: float = 0.03):
        self.cfg = cfg
        self.opener = build_opener(cfg)
        self._lock = threading.Lock()
        self._last = 0.0
        self.min_interval = min_interval
        self.calls = 0

    # -- cache ------------------------------------------------------------
    def _path(self, name: str) -> Path:
        CACHE.mkdir(parents=True, exist_ok=True)
        return CACHE / (re.sub(r"[^A-Za-z0-9._-]+", "_", name) + ".json")

    def _read(self, name: str, ttl_hours: float):
        p = self._path(name)
        if not p.exists():
            return None, False
        try:
            rec = json.loads(p.read_text(encoding="utf-8"))
            fetched = datetime.fromisoformat(rec["fetched_at"])
            fresh = datetime.now(timezone.utc) - fetched <= timedelta(hours=float(ttl_hours))
            return rec.get("data"), fresh
        except Exception:
            return None, False

    def _write(self, name: str, data) -> None:
        rec = {"fetched_at": datetime.now(timezone.utc).isoformat(), "data": data}
        self._path(name).write_text(json.dumps(rec), encoding="utf-8")

    # -- http -------------------------------------------------------------
    def _wait(self):
        with self._lock:
            wait = self.min_interval - (time.time() - self._last)
            if wait > 0:
                time.sleep(wait)
            self._last = time.time()

    def _fetch(self, path: str, params: Optional[dict] = None):
        params = dict(params or {})
        headers = {"Accept": "application/json", "User-Agent": UA}
        if self.cfg.tmdb_read_token:
            headers["Authorization"] = "Bearer " + self.cfg.tmdb_read_token
        elif self.cfg.tmdb_api_key:
            params["api_key"] = self.cfg.tmdb_api_key
        else:
            raise TMDBAuthError("No TMDB key is set.")
        url = API + path + ("?" + urllib.parse.urlencode(params) if params else "")
        last = None
        for i in range(5):
            self._wait()
            req = urllib.request.Request(url, headers=headers)
            try:
                with self.opener.open(req, timeout=30) as resp:
                    self.calls += 1
                    return resp.status, json.loads(resp.read().decode("utf-8") or "null")
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    return 404, None
                if e.code in (401, 403):
                    raise TMDBAuthError("TMDB did not accept the key. Check [tmdb] read_token in config.ini.")
                if e.code == 429:
                    retry = e.headers.get("Retry-After") if e.headers else None
                    time.sleep(float(retry) if retry and retry.isdigit() else 1.5 * (i + 1))
                    last = e
                    continue
                last = e
            except Exception as e:  # network errors: never include the URL (it may carry api_key)
                last = e
            time.sleep(0.8 * (i + 1))
        raise RuntimeError(f"TMDB request failed ({type(last).__name__})")

    def peek(self, cache_name: str, ttl_hours: float):
        """A fresh cached answer, or None. Never touches the network."""
        data, fresh = self._read(cache_name, ttl_hours)
        return data if fresh else None

    def get(self, path: str, params: Optional[dict], cache_name: str, ttl_hours: float):
        data, fresh = self._read(cache_name, ttl_hours)
        if fresh:
            return data
        try:
            status, fetched = self._fetch(path, params)
        except TMDBAuthError:
            raise
        except Exception:
            if data is not None:
                return data  # stale cache beats nothing
            raise
        if status == 200:
            self._write(cache_name, fetched)
            return fetched
        if status == 404:
            self._write(cache_name, None)
            return None
        return data

    # -- endpoints ----------------------------------------------------------
    def check(self) -> bool:
        status, _ = self._fetch("/authentication")
        return status == 200

    def movie(self, tmdb_id: int, ttl_hours: float = 720):
        return self.get(f"/movie/{int(tmdb_id)}", {"language": "en-US"}, f"movie-{int(tmdb_id)}", ttl_hours)

    def movie_full(self, tmdb_id: int, ttl_hours: float = 168):
        return self.get(
            f"/movie/{int(tmdb_id)}",
            {"language": "en-US", "append_to_response": "release_dates"},
            f"moviefull-{int(tmdb_id)}", ttl_hours,
        )

    def collection(self, cid: int, ttl_hours: float = 72):
        return self.get(f"/collection/{int(cid)}", {"language": "en-US"}, f"collection-{int(cid)}", ttl_hours)

    def find_imdb(self, imdb_id: str):
        imdb_id = str(imdb_id).replace("imdb://", "")
        data = self.get(f"/find/{urllib.parse.quote(imdb_id)}", {"external_source": "imdb_id"},
                        f"find-{imdb_id}", 720)
        rows = (data or {}).get("movie_results") or []
        return rows[0].get("id") if rows else None

    def poster(self, key: str, poster_path: str) -> Optional[Path]:
        """Download a small poster once and keep it on disk (served locally)."""
        if not poster_path or not re.fullmatch(r"/[A-Za-z0-9_.-]+\.(jpg|png)", poster_path):
            return None
        POSTERS.mkdir(parents=True, exist_ok=True)
        dest = POSTERS / f"{re.sub(r'[^A-Za-z0-9_-]', '_', key)}.jpg"
        if dest.exists() and dest.stat().st_size > 0:
            return dest
        req = urllib.request.Request(IMAGE_BASE + poster_path, headers={"User-Agent": UA})
        try:
            with self.opener.open(req, timeout=30) as resp:
                data = resp.read()
            if data:
                dest.write_bytes(data)
                return dest
        except Exception:
            return None
        return None

    # -- For You (2026.12.01): cached a week, page 1 only, to keep usage light --
    def recs(self, kind: str, tmdb_id: int, which: str = "recommendations", ttl_hours: float = 168):
        kind = "tv" if kind == "tv" else "movie"
        which = "similar" if which == "similar" else "recommendations"
        data = self.get(f"/{kind}/{int(tmdb_id)}/{which}", {"language": "en-US", "page": 1},
                        f"{which}-{kind}-{int(tmdb_id)}", ttl_hours)
        return (data or {}).get("results") or []

    def tv_external_ids(self, tmdb_id: int):
        return self.get(f"/tv/{int(tmdb_id)}/external_ids", None, f"tvext-{int(tmdb_id)}", 720) or {}

    def find_tvdb(self, tvdb_id):
        tvdb_id = str(tvdb_id or "").strip()
        if not tvdb_id.isdigit():
            return None
        data = self.get(f"/find/{tvdb_id}", {"external_source": "tvdb_id"}, f"findtvdb-{tvdb_id}", 720)
        rows = (data or {}).get("tv_results") or []
        return rows[0].get("id") if rows else None
