"""Lightweight, read-only connection checks. Errors never include secrets."""
from __future__ import annotations

import re
import threading
import time
import urllib.error
import urllib.request
from typing import Optional

from .config import plex_pair
from .httputil import build_opener, http_json, opener_for
from .util import CLIENT_ID, UA, now_local_str

SLOW_MS = 2500
CHECK_TIMEOUT = 8

# Last result is reused so the 2s refresh poll never re-hits the services.
_LOCK = threading.Lock()
def _blank(label: str, state: str = "unknown") -> dict:
    return {
        "state": state,  # ok, slow, error, disabled, unknown
        "label": label,
        "detail": "",
        "ms": None,
        "error": None,
    }


_CACHE = {
    "checked_at": "",
    "checked_epoch": 0.0,
    "plex": _blank("Plex"),
    "qbittorrent": _blank("qBittorrent"),
    "tvmaze": _blank("TVmaze"),
}


def sanitize_error(exc, cfg=None) -> str:
    msg = type(exc).__name__
    raw = str(exc) or ""
    raw = re.sub(r"(?i)(token|password|passwd|secret|authorization)[=:]\s*\S+", r"\1=…", raw)
    raw = re.sub(r"(?i)X-Plex-Token[=:]\s*\S+", "X-Plex-Token=…", raw)
    raw = re.sub(r"(https?://[^/\s?]+)[^\s]*", r"\1", raw)
    if cfg is not None:
        vals = cfg.secret_values() if hasattr(cfg, "secret_values") else [
            getattr(cfg, "plex_token", "") or "", getattr(cfg, "qbit_password", "") or ""]
        for v in vals:
            if v:
                raw = raw.replace(v, "…")
    raw = re.sub(r"\s+", " ", raw).strip()
    if raw:
        return f"{msg}: {raw}"[:240]
    return msg


def _snapshot() -> dict:
    return {
        "checked_at": _CACHE["checked_at"],
        "plex": dict(_CACHE["plex"]),
        "qbittorrent": dict(_CACHE["qbittorrent"]),
        "tvmaze": dict(_CACHE["tvmaze"]),
    }


def cached() -> dict:
    with _LOCK:
        return _snapshot()


def _set_cache(result: dict) -> dict:
    with _LOCK:
        _CACHE.update(result)
        _CACHE["checked_epoch"] = time.time()
        return _snapshot()


def check_all(cfg, force: bool = False) -> dict:
    """Run cheap GETs against Plex, qBittorrent, and TVmaze. Cached briefly."""
    with _LOCK:
        age = time.time() - float(_CACHE.get("checked_epoch") or 0)
        if not force and _CACHE["checked_at"] and age < 15:
            return _snapshot()

    results = {
        "checked_at": now_local_str(),
        "plex": _blank("Jellyfin" if getattr(cfg, "media_backend", "plex") == "jellyfin" else "Plex"),
        "qbittorrent": _blank("Downloads"),
        "tvmaze": _blank("TVmaze"),
    }
    threads = [
        threading.Thread(target=lambda: results.__setitem__("plex", _check_plex(cfg))),
        threading.Thread(target=lambda: results.__setitem__("qbittorrent", _check_qbit(cfg))),
        threading.Thread(target=lambda: results.__setitem__("tvmaze", _check_tvmaze(cfg))),
    ]
    for t in threads:
        t.daemon = True
        t.start()
    deadline = time.monotonic() + CHECK_TIMEOUT + 2
    for t in threads:
        t.join(timeout=max(0.0, deadline - time.monotonic()))
    snap = dict(results)  # a check that answers late can't change what was reported
    for key, t in zip(("plex", "qbittorrent", "tvmaze"), threads):
        if t.is_alive():
            entry = dict(snap[key])
            entry["state"] = "error"
            entry["error"] = "Timed out waiting for a reply."
            snap[key] = entry
    return _set_cache(snap)


def _color(ok: bool, ms: Optional[float], error: Optional[str]) -> str:
    if not ok:
        return "error"
    if ms is not None and ms >= SLOW_MS:
        return "slow"
    return "ok"


def _check_jellyfin(cfg) -> dict:
    from . import jellyfin
    out = _blank("Jellyfin")
    t0 = time.perf_counter()
    res = jellyfin.check(cfg, timeout=CHECK_TIMEOUT)
    ms = int((time.perf_counter() - t0) * 1000)
    out["ms"] = ms
    if res.get("ok"):
        out["detail"] = ("v" + res["version"]) if res.get("version") else "Connected"
        out["state"] = _color(True, ms, None)
    else:
        out["state"] = "error"
        out["error"] = sanitize_error(RuntimeError(res.get("error") or "Not connected"), cfg).split(": ", 1)[-1]
    return out


def _check_plex(cfg) -> dict:
    if (getattr(cfg, "media_backend", "plex") or "plex") == "jellyfin":
        return _check_jellyfin(cfg)
    if (getattr(cfg, "media_backend", "plex") or "plex") == "none":
        out = _blank("Media server")
        out["state"] = "disabled"
        out["detail"] = "Not used: streaming and cable only."
        return out
    out = _blank("Plex")
    if not getattr(cfg, "plex_url", ""):
        out["state"] = "error"
        out["error"] = "No Plex address yet. Add it under Settings."
        return out
    if not getattr(cfg, "plex_token", ""):
        out["state"] = "error"
        out["error"] = "No Plex token yet. Add it under Settings."
        return out
    t0 = time.perf_counter()
    base, token = plex_pair(cfg)
    try:
        opener = opener_for(cfg)
        headers = {
            "X-Plex-Token": token,
            "X-Plex-Client-Identifier": CLIENT_ID,
            "Accept": "application/json",
            "User-Agent": UA,
        }
        url = base.rstrip("/") + "/identity"
        status, data = http_json(url, opener, headers, timeout=CHECK_TIMEOUT, retries=2)
        ms = int((time.perf_counter() - t0) * 1000)
        out["ms"] = ms
        if status != 200 or not isinstance(data, dict):
            out["state"] = "error"
            out["error"] = f"Unexpected response ({status})."
            return out
        mc = data.get("MediaContainer") or data
        version = mc.get("version") or ""
        out["detail"] = f"v{version}" if version else "Connected"
        out["state"] = _color(True, ms, None)
    except Exception as e:
        out["ms"] = int((time.perf_counter() - t0) * 1000)
        out["state"] = "error"
        out["error"] = sanitize_error(e, cfg)
    return out


def _check_qbit(cfg) -> dict:
    from . import downloaders
    out = _blank(downloaders.label(cfg) if hasattr(cfg, "download_client") else "qBittorrent")
    active = cfg.downloads_active() if hasattr(cfg, "downloads_active") else not (
        getattr(cfg, "no_qbit", False) or not getattr(cfg, "qbit_enabled", True))
    if not active:
        out["state"] = "disabled"
        out["detail"] = "Disabled in config"
        if getattr(cfg, "download_client", "") == "none":
            out["label"] = "Downloads"
        return out
    t0 = time.perf_counter()
    try:
        ok, detail, err = downloaders.check(cfg, timeout=CHECK_TIMEOUT)
        ms = int((time.perf_counter() - t0) * 1000)
        out["ms"] = ms
        if ok:
            out["detail"] = detail or "Connected"
            out["state"] = _color(True, ms, None)
        else:
            out["state"] = "error"
            out["error"] = err or "Could not reach qBittorrent."
            out["detail"] = ""
    except Exception as e:
        out["ms"] = int((time.perf_counter() - t0) * 1000)
        out["state"] = "error"
        out["error"] = sanitize_error(e, cfg)
    return out


def _check_tvmaze(cfg) -> dict:
    """Tiny, cache-safe ping: one known show record. Not written into the library cache."""
    import ssl
    out = _blank("TVmaze")
    t0 = time.perf_counter()
    try:
        opener = build_opener(cfg)
        # Show id 1 is a stable, tiny public record.
        status, data = http_json(
            "https://api.tvmaze.com/shows/1",
            opener,
            {"Accept": "application/json", "User-Agent": UA},
            timeout=CHECK_TIMEOUT,
            retries=2,
        )
        ms = int((time.perf_counter() - t0) * 1000)
        out["ms"] = ms
        if status == 200 and isinstance(data, dict) and data.get("id") == 1:
            out["detail"] = "api.tvmaze.com"
            out["state"] = _color(True, ms, None)
        elif status == 429:
            out["state"] = "slow"
            out["detail"] = "Rate limited"
            out["error"] = "TVmaze asked us to slow down (HTTP 429)."
        else:
            out["state"] = "error"
            out["error"] = f"Unexpected response ({status})."
    except Exception as e:
        out["ms"] = int((time.perf_counter() - t0) * 1000)
        out["state"] = "error"
        out["error"] = sanitize_error(e, cfg)
    return out
