"""Admin Settings: read (with secrets masked), test, validate and save config.ini.

Secrets (Plex token, qBittorrent password, TMDB key) are never sent back to
the browser; only whether one is set and its last 4 characters. Nothing
here logs values.
"""
from __future__ import annotations

import math
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
from pathlib import Path

from . import configwrite, netinfo
from .db import APP_DIR
from .paths import RESTART_HOW
from .httputil import http_json, opener_for
from .util import CLIENT_ID, UA

TEMPLATE = APP_DIR / "config.example.ini"
TZ_SUGGEST = [
    "America/Chicago", "America/New_York", "America/Denver", "America/Phoenix", "America/Los_Angeles",
    "America/Anchorage", "Pacific/Honolulu", "America/Toronto", "America/Vancouver", "Europe/London", "UTC",
]


def _bool(v) -> bool:
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def mask(value: str) -> dict:
    value = value or ""
    return {"set": bool(value), "last4": value[-4:] if len(value) >= 8 else ""}


def detect_tmdb(value: str) -> str:
    v = (value or "").strip()
    if re.fullmatch(r"[0-9a-fA-F]{32}", v):
        return "api_key"
    if v.startswith("eyJ") and v.count(".") == 2 and re.fullmatch(r"[A-Za-z0-9_\-.]+", v):
        return "read_token"
    return ""


class _Probe:
    """A throwaway config-like object for testing values before saving."""
    def __init__(self, cfg, **kw):
        for name, v in vars(cfg).items():
            if not name.startswith("_"):
                setattr(self, name, v)
        for name in ("plex_url", "plex_token", "plex_connect_ip", "qbit_url", "qbit_user", "qbit_password",
                     "tmdb_read_token", "tmdb_api_key"):
            setattr(self, name, getattr(cfg, name, ""))
        self.tmdb_enabled = True
        self.qbit_enabled = True
        self.no_qbit = False
        for k, v in kw.items():
            setattr(self, k, v)


def needs_setup(cfg) -> bool:
    if hasattr(cfg, "media_ready"):
        return not cfg.media_ready()
    return not getattr(cfg, "plex_token", "")


CLIENT_FIELDS = {
    # client: (fields shown in Settings)
    "qbittorrent": ("url", "username", "password"),
    "transmission": ("url", "username", "password"),
    "deluge": ("url", "password"),
    "sabnzbd": ("url", "api_key", "username", "password"),
    "nzbget": ("url", "username", "password"),
    "none": (),
}


def running_restart_needed(cfg) -> dict:
    """Compare restart-only values in config.ini with what is running now."""
    file = cfg.file_values()
    run = getattr(cfg, "running", {}) or {}
    diffs = []
    for name in ("host", "port", "family_mode"):
        if name in cfg.cli_overrides:
            continue
        if run and run.get(name) != getattr(file, name):
            diffs.append(name)
    return {"restart_needed": bool(diffs), "changed": diffs}


def public(cfg) -> dict:
    file = cfg.file_values()
    out = {
        "config_exists": Path(cfg.path).exists(),
        "needs_setup": needs_setup(cfg),
        "can_restart": can_restart(),
        "under_systemd": bool(os.environ.get("INVOCATION_ID")),
        "plex": {
            "url": cfg.plex_url, "connect_ip": cfg.plex_connect_ip,
            "token": dict(mask(cfg.plex_token), source=cfg.plex_token_source),
            "libraries": list(cfg.libraries), "movie_libraries": list(getattr(cfg, "movie_libraries", [])),
        },
        "qbittorrent": {
            "enabled": bool(file.qbit_enabled), "url": cfg.qbit_url, "username": cfg.qbit_user,
            "password": dict(mask(cfg.qbit_password), source=cfg.qbit_password_source),
            "disabled_by_flag": bool(cfg.cli_overrides.get("no_qbit")),
        },
        "media": {"backend": getattr(cfg, "media_backend", "plex")},
        "jellyfin": {
            "url": getattr(cfg, "jellyfin_url", ""), "user": getattr(cfg, "jellyfin_user", ""),
            "api_key": dict(mask(getattr(cfg, "jellyfin_api_key", "")), source=getattr(cfg, "jellyfin_api_key_source", "")),
            "libraries": list(getattr(cfg, "jellyfin_libraries", [])),
            "movie_libraries": list(getattr(cfg, "jellyfin_movie_libraries", [])),
        },
        "downloads": _downloads_public(cfg, file),
        "privacy": _privacy(cfg),
        "ratings_import": {"on": bool(getattr(cfg, "import_ratings", True)),
                           "source": "Jellyfin" if getattr(cfg, "media_backend", "plex") == "jellyfin" else "Plex"},
        "about": {"version": _version()},
        "tmdb": {
            "token": dict(mask(cfg.tmdb_read_token or cfg.tmdb_api_key), source=cfg.tmdb_source,
                          kind="read_token" if cfg.tmdb_read_token else ("api_key" if cfg.tmdb_api_key else "")),
            "country": cfg.tmdb_country,
        },
        "refresh": {"daily_refresh": cfg.daily_refresh or "off", "timezone": cfg.timezone,
                    "interval_hours": cfg.interval_hours, "timezones": TZ_SUGGEST},
        "schedule": {"schedule_country": cfg.schedule_country, "schedule_images": bool(cfg.schedule_images)},
        "sharing": {"family_mode": bool(file.family_mode), "host": file.host, "port": file.port,
                    "auto_track_requests": bool(cfg.auto_track_requests),
                    "running": getattr(cfg, "running", {}), "cli": {k: True for k in cfg.cli_overrides if k in ("host", "port")},
                    "addresses": netinfo.addresses(int((getattr(cfg, "running", {}) or {}).get("port") or file.port)),
                    "local_name": bool(getattr(cfg, "local_name", False)),
                    "localname": _localname_status(cfg)},
        "look": {"theme": getattr(cfg, "theme", "auto")},
        "streaming": {"services": list(getattr(cfg, "streaming_services", []) or []),
                      "cable": bool(getattr(cfg, "streaming_cable", False)),
                      "region": getattr(cfg, "streaming_region", "US")},
        "unfinished": {"unfinished_days": int(getattr(cfg, "unfinished_days", 14) or 14)},
        "rss": _rss_public(cfg),
    }
    out.update(running_restart_needed(cfg))
    return out


def _rss_public(cfg) -> dict:
    from . import rssfeed
    url = getattr(cfg, "rss_feed_url", "") or ""
    # Only the site name is ever sent back to the page: the rest of the address is a private key.
    feed = {"set": bool(url), "last4": "", "source": getattr(cfg, "rss_source", ""),
            "host": (urllib.parse.urlparse(url).hostname or "") if url else ""}
    return {"feed": feed, "minutes": int(getattr(cfg, "rss_minutes", 15) or 15), "status": rssfeed.status(cfg)}


def test_rss(cfg, url=None) -> dict:
    from . import rssfeed
    url = (url or getattr(cfg, "rss_feed_url", "") or "").strip()
    if not url:
        return {"ok": False, "error": "Paste the RSS feed address first."}
    if not rssfeed.valid_url(url):
        return {"ok": False, "error": "That doesn’t look like a web address. It should start with https://"}
    probe = _Probe(cfg, rss_feed_url=url)
    try:
        items = rssfeed.fetch(probe, url, timeout=20)
    except Exception as e:
        return {"ok": False, "error": rssfeed.friendly_error(e)}
    if not items:
        return {"ok": True, "detail": "The feed answered but has no items right now"}
    return {"ok": True, "detail": f"The feed works: {len(items)} item{'s' if len(items) != 1 else ''} right now"}


def _version() -> str:
    from .util import APP_VERSION
    return APP_VERSION


def _privacy(cfg) -> dict:
    from . import privacy
    return privacy.summary(cfg)


def _downloads_public(cfg, file) -> dict:
    clients = {}
    for c in ("transmission", "deluge", "sabnzbd", "nzbget"):
        clients[c] = {
            "url": getattr(cfg, f"{c}_url", ""), "username": getattr(cfg, f"{c}_username", ""),
            "password": dict(mask(getattr(cfg, f"{c}_password", "")), source=getattr(cfg, f"{c}_password_source", "")),
        }
    clients["sabnzbd"]["api_key"] = dict(mask(getattr(cfg, "sabnzbd_api_key", "")), source=getattr(cfg, "sabnzbd_api_key_source", ""))
    client = getattr(cfg, "download_client", "qbittorrent")
    if client == "qbittorrent" and not getattr(file, "qbit_enabled", True):
        client = "none"            # older configs: [qbittorrent] enabled = false means "no download client"
    return {"client": client, "clients": clients, "fields": {k: list(v) for k, v in CLIENT_FIELDS.items()}}


# ---------------------------------------------------------------------------
# connection tests (return plain-English results; never echo secrets)
# ---------------------------------------------------------------------------
def _localname_status(cfg) -> dict:
    try:
        from . import localname
        return localname.status(cfg)
    except Exception:
        return {}


def _url_ok(url: str) -> bool:
    try:
        u = urllib.parse.urlparse(url)
    except ValueError:
        return False
    return u.scheme in ("http", "https") and bool(u.netloc)


def _plex_direct_ip(url: str) -> str:
    """https://1-2-3-4.<hash>.plex.direct:32400 encodes its own IP address."""
    import re as _re
    m = _re.match(r"https://(\d{1,3}(?:-\d{1,3}){3})\.[0-9a-f]+\.plex\.direct(?::\d+)?$", url.strip().rstrip("/"), _re.I)
    if not m:
        return ""
    ip = m.group(1).replace("-", ".")
    return ip if all(0 <= int(x) <= 255 for x in ip.split(".")) else ""


def test_plex(cfg, url=None, token=None, connect_ip=None) -> dict:
    res = _test_plex(cfg, url, token, connect_ip)
    u = (url if url is not None else cfg.plex_url)
    cip = (connect_ip if connect_ip is not None else cfg.plex_connect_ip).strip()
    derived = _plex_direct_ip(u or "")
    if not res["ok"] and not cip and derived and "reach" in res["error"]:
        # plex.direct names often don't resolve on home routers; the IP is in the name.
        res2 = _test_plex(cfg, url, token, derived)
        if res2["ok"]:
            res2["connect_ip"] = derived
            res2["detail"] += f" (using {derived} from the plex.direct address)"
            return res2
    return res


def _test_plex(cfg, url=None, token=None, connect_ip=None) -> dict:
    url = (url if url is not None else cfg.plex_url).strip().rstrip("/")
    token = token or cfg.plex_token
    if not _url_ok(url):
        return {"ok": False, "error": "Enter the Plex address, like http://192.168.1.10:32400"}
    if not token:
        return {"ok": False, "error": "Enter your Plex token."}
    probe = _Probe(cfg, plex_url=url, plex_token=token,
                   plex_connect_ip=(connect_ip if connect_ip is not None else cfg.plex_connect_ip).strip())
    headers = {"X-Plex-Token": token, "X-Plex-Client-Identifier": CLIENT_ID, "Accept": "application/json",
               "User-Agent": UA}
    t0 = time.perf_counter()
    try:
        status, ident = http_json(url + "/identity", opener_for(probe), headers, timeout=10, retries=1)
        status2, secs = http_json(url + "/library/sections", opener_for(probe), headers, timeout=15, retries=1)
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            return {"ok": False, "error": "Plex didn’t accept that token."}
        return {"ok": False, "error": f"Plex answered with an error ({e.code})."}
    except Exception:
        return {"ok": False, "error": "Couldn’t reach Plex at that address. Check the IP and port (usually 32400)."}
    if status != 200 or status2 != 200 or not isinstance(secs, dict):
        return {"ok": False, "error": "That address answered, but it doesn’t look like Plex."}
    mc = (ident or {}).get("MediaContainer") or {}
    dirs = (secs.get("MediaContainer") or {}).get("Directory") or []
    return {
        "ok": True,
        "detail": "Connected to Plex" + (f" v{mc.get('version')}" if mc.get("version") else "")
                  + f" in {int((time.perf_counter() - t0) * 1000)} ms",
        "tv_libraries": [d.get("title") for d in dirs if d.get("type") == "show" and d.get("title")],
        "movie_libraries": [d.get("title") for d in dirs if d.get("type") == "movie" and d.get("title")],
    }


def test_qbit(cfg, url=None, username=None, password=None) -> dict:
    from . import qbit
    url = (url if url is not None else cfg.qbit_url).strip().rstrip("/")
    if not _url_ok(url):
        return {"ok": False, "error": "Enter the qBittorrent Web UI address, like http://127.0.0.1:8080"}
    probe = _Probe(cfg, download_client="qbittorrent", qbit_url=url,
                   qbit_user=(username if username is not None else cfg.qbit_user),
                   qbit_password=password or cfg.qbit_password)
    ok, detail, err = qbit.check_app(probe, timeout=8)
    if ok:
        return {"ok": True, "detail": f"Connected to qBittorrent {detail}".strip()}
    if err == "Login was not accepted.":
        return {"ok": False, "error": "qBittorrent didn’t accept that username or password."}
    return {"ok": False, "error": "Couldn’t reach qBittorrent’s Web UI at that address."}


def test_jellyfin(cfg, url=None, api_key=None) -> dict:
    from . import jellyfin
    url = (url if url is not None else cfg.jellyfin_url).strip().rstrip("/")
    if not _url_ok(url):
        return {"ok": False, "error": "Enter the Jellyfin address, like http://192.168.1.10:8096"}
    probe = _Probe(cfg, media_backend="jellyfin", jellyfin_url=url, jellyfin_api_key=api_key or cfg.jellyfin_api_key)
    return jellyfin.check(probe)


def test_downloads(cfg, client: str, body: dict) -> dict:
    from . import downloaders
    from .config import DOWNLOAD_CLIENTS
    client = (client or "").lower()
    if client not in DOWNLOAD_CLIENTS or client == "none":
        return {"ok": False, "error": "Pick a download client first."}
    if client == "qbittorrent":
        return test_qbit(cfg, url=body.get("url"), username=body.get("username"),
                         password=str(body.get("password") or "") or None)
    url = configwrite.clean_value(body.get("url") or getattr(cfg, f"{client}_url", "")).rstrip("/")
    if not _url_ok(url):
        return {"ok": False, "error": "Enter the address, like " + {"transmission": "http://127.0.0.1:9091",
                "deluge": "http://127.0.0.1:8112", "sabnzbd": "http://127.0.0.1:8080", "nzbget": "http://127.0.0.1:6789"}[client]}
    kw = {"download_client": client, f"{client}_url": url,
          f"{client}_username": configwrite.clean_value(body.get("username", getattr(cfg, f"{client}_username", ""))),
          f"{client}_password": configwrite.clean_value(body.get("password") or "") or getattr(cfg, f"{client}_password", "")}
    if client == "sabnzbd":
        kw["sabnzbd_api_key"] = configwrite.clean_value(body.get("api_key") or "") or cfg.sabnzbd_api_key
    probe = _Probe(cfg, **kw)
    ok, detail, err = downloaders.check(probe, timeout=8)
    if ok:
        return {"ok": True, "detail": f"Connected to {detail}".strip()}
    return {"ok": False, "error": err or "That didn’t work."}


def test_tmdb(cfg, value=None) -> dict:
    from . import tmdb
    value = (value or "").strip()
    if value:
        kind = detect_tmdb(value)
        if not kind:
            return {"ok": False, "error": "That doesn’t look like a TMDB key. Paste the long API Read Access Token (starts with eyJ) or the 32-character v3 API key."}
        probe = _Probe(cfg, tmdb_read_token=value if kind == "read_token" else "",
                       tmdb_api_key=value if kind == "api_key" else "")
    else:
        if not (cfg.tmdb_read_token or cfg.tmdb_api_key):
            return {"ok": False, "error": "Paste your TMDB key first."}
        probe = _Probe(cfg)
        kind = "read_token" if cfg.tmdb_read_token else "api_key"
    try:
        ok = tmdb.TMDB(probe).check()
    except tmdb.TMDBAuthError:
        return {"ok": False, "error": "TMDB didn’t accept that key. Copy it again from themoviedb.org → Settings → API."}
    except Exception:
        return {"ok": False, "error": "Couldn’t reach TMDB right now. Check the internet connection and try again."}
    if not ok:
        return {"ok": False, "error": "TMDB didn’t accept that key."}
    return {"ok": True, "kind": kind,
            "detail": "TMDB accepted the " + ("API Read Access Token" if kind == "read_token" else "v3 API key") + "."}


# ---------------------------------------------------------------------------
# saving
# ---------------------------------------------------------------------------
def _write(cfg, updates: dict) -> None:
    configwrite.write_config(Path(cfg.path), updates, template=TEMPLATE)
    cfg.reload_live()
    try:
        from . import health
        health.check_all(cfg, force=True)
    except Exception:
        pass


def _names(v) -> list:
    if isinstance(v, str):
        v = v.split(",")
    out = []
    for x in v or []:
        x = configwrite.clean_value(x)
        if "," in x:
            raise ValueError("Library names can’t contain commas.")
        if x and x not in out:
            out.append(x)
    return out


def save_section(cfg, section: str, body: dict) -> dict:
    """Validate, then save. Returns {ok, message, restart_needed?, ...}."""
    if section == "plex":
        url = configwrite.clean_value(body.get("url", cfg.plex_url)).rstrip("/")
        token_in = configwrite.clean_value(body.get("token") or "")
        cip = configwrite.clean_value(body.get("connect_ip", cfg.plex_connect_ip))
        libs = _names(body.get("libraries", cfg.libraries))
        mlibs = _names(body.get("movie_libraries", getattr(cfg, "movie_libraries", [])))
        res = test_plex(cfg, url=url, token=token_in or None, connect_ip=cip)
        if not res["ok"]:
            return {"ok": False, "error": res["error"]}
        bad = [n for n in libs if n not in res["tv_libraries"]] + [n for n in mlibs if n not in res["movie_libraries"]]
        if bad:
            return {"ok": False, "error": "These libraries aren’t on that Plex server: " + ", ".join(bad)}
        if not libs and res["tv_libraries"]:
            libs = list(res["tv_libraries"])
        cip = res.get("connect_ip") or cip
        upd = {"url": url, "connect_ip": cip, "libraries": ", ".join(libs), "movie_libraries": ", ".join(mlibs)}
        if token_in:
            upd["token"] = token_in
        _write(cfg, {"plex": upd, "media": {"backend": "plex"}})
        return {"ok": True, "message": "Plex settings saved. " + res["detail"] + ".",
                "offer_refresh": True}
    if section == "qbittorrent":
        enabled = _bool(body.get("enabled", cfg.qbit_enabled))
        url = configwrite.clean_value(body.get("url", cfg.qbit_url)).rstrip("/")
        user = configwrite.clean_value(body.get("username", cfg.qbit_user))
        pw = configwrite.clean_value(body.get("password") or "")
        if enabled:
            res = test_qbit(cfg, url=url, username=user, password=pw or None)
            if not res["ok"]:
                return {"ok": False, "error": res["error"] + " (Turn qBittorrent off if you don’t use it.)"}
        elif not _url_ok(url):
            url = cfg.qbit_url
        upd = {"enabled": "true" if enabled else "false", "url": url, "username": user}
        if pw:
            upd["password"] = pw
        _write(cfg, {"qbittorrent": upd})
        return {"ok": True, "message": "qBittorrent settings saved." + (" " + res["detail"] + "." if enabled else " qBittorrent is off.")}
    if section == "jellyfin":
        url = configwrite.clean_value(body.get("url", cfg.jellyfin_url)).rstrip("/")
        key_in = configwrite.clean_value(body.get("api_key") or "")
        user = configwrite.clean_value(body.get("user", cfg.jellyfin_user))
        libs = _names(body.get("libraries", cfg.jellyfin_libraries))
        mlibs = _names(body.get("movie_libraries", cfg.jellyfin_movie_libraries))
        res = test_jellyfin(cfg, url=url, api_key=key_in or None)
        if not res["ok"]:
            return {"ok": False, "error": res["error"]}
        bad = [n for n in libs if n not in res["tv_libraries"]] + [n for n in mlibs if n not in res["movie_libraries"]]
        if bad:
            return {"ok": False, "error": "These libraries aren’t on that Jellyfin server: " + ", ".join(bad)}
        if not libs and res["tv_libraries"]:
            libs = list(res["tv_libraries"])
        upd = {"url": url, "user": user, "libraries": ", ".join(libs), "movie_libraries": ", ".join(mlibs)}
        if key_in:
            upd["api_key"] = key_in
        _write(cfg, {"jellyfin": upd, "media": {"backend": "jellyfin"}})
        return {"ok": True, "message": "Jellyfin settings saved. " + res["detail"] + ".", "offer_refresh": True}
    if section == "jellyfin_key_remove":
        _write(cfg, {"jellyfin": {"api_key": ""}})
        return {"ok": True, "message": "Jellyfin API key removed."}
    if section == "downloads":
        from .config import DOWNLOAD_CLIENTS
        client = configwrite.clean_value(body.get("client", cfg.download_client)).lower()
        if client not in DOWNLOAD_CLIENTS:
            return {"ok": False, "error": "Pick a download client from the list."}
        if client == "none":
            _write(cfg, {"downloads": {"client": "none"}, "qbittorrent": {"enabled": "false"}})
            return {"ok": True, "message": "Download client turned off. Wanted won’t show download progress."}
        if client == "qbittorrent":
            body = dict(body, enabled=True)
            res = save_section(cfg, "qbittorrent", body)
            if res.get("ok"):
                _write(cfg, {"downloads": {"client": "qbittorrent"}})
            return res
        res = test_downloads(cfg, client, body)
        if not res["ok"]:
            return {"ok": False, "error": res["error"] + " (Pick “None” if you don’t use a download client.)"}
        upd = {"url": configwrite.clean_value(body.get("url") or getattr(cfg, f"{client}_url", "")).rstrip("/")}
        if "username" in CLIENT_FIELDS[client]:
            upd["username"] = configwrite.clean_value(body.get("username", getattr(cfg, f"{client}_username", "")))
        pw = configwrite.clean_value(body.get("password") or "")
        if pw:
            upd["password"] = pw
        if client == "sabnzbd" and configwrite.clean_value(body.get("api_key") or ""):
            upd["api_key"] = configwrite.clean_value(body.get("api_key"))
        _write(cfg, {client: upd, "downloads": {"client": client}})
        return {"ok": True, "message": f"Download client saved. {res['detail']}."}
    if section in ("transmission_password_remove", "deluge_password_remove", "sabnzbd_password_remove", "nzbget_password_remove"):
        c = section.split("_")[0]
        _write(cfg, {c: {"password": ""}})
        return {"ok": True, "message": "Password removed."}
    if section == "sabnzbd_key_remove":
        _write(cfg, {"sabnzbd": {"api_key": ""}})
        return {"ok": True, "message": "SABnzbd API key removed."}
    if section == "streaming":
        raw = body.get("services", getattr(cfg, "streaming_services", []))
        if isinstance(raw, str):
            raw = raw.split(",")
        ids = []
        for x in raw or []:
            try:
                v = int(x)
            except (TypeError, ValueError):
                continue
            if 0 < v < 100000 and v not in ids:
                ids.append(v)
        cable = _bool(body.get("cable", getattr(cfg, "streaming_cable", False)))
        reg = configwrite.clean_value(str(body.get("region") or getattr(cfg, "streaming_region", "US"))).upper()
        if not re.fullmatch(r"[A-Z]{2}", reg):
            return {"ok": False, "error": "Use a two-letter country code, like US."}
        _write(cfg, {"streaming": {"services": ",".join(str(i) for i in ids[:40]), "cable": "true" if cable else "false",
                                   "region": reg}})
        n = len(ids) + (1 if cable else 0)
        return {"ok": True, "message": f"Saved {n} service{'s' if n != 1 else ''}." if n else "Streaming services cleared."}
    if section == "rss":
        from . import rssfeed
        url = configwrite.clean_value(body.get("feed_url") or "")
        try:
            mins = max(rssfeed.MIN_MINUTES, min(rssfeed.MAX_MINUTES, int(body.get("check_minutes") or getattr(cfg, "rss_minutes", 15) or 15)))
        except (TypeError, ValueError):
            return {"ok": False, "error": "Check every … minutes should be a number, like 15."}
        if not url and not getattr(cfg, "rss_feed_url", ""):
            return {"ok": False, "error": "Paste the RSS feed address first."}
        upd = {"check_minutes": str(mins)}
        msg = "RSS settings saved."
        changed = False
        if url:
            res = test_rss(cfg, url)
            if not res["ok"]:
                return {"ok": False, "error": res["error"]}
            changed = url != getattr(cfg, "rss_feed_url", "")
            upd["feed_url"] = url
            msg = res["detail"] + ". Saved."
        if changed:
            # A different feed: start fresh, but only once the new address is saved.
            rssfeed.replace_feed(lambda: _write(cfg, {"rss": upd}), old_url=getattr(cfg, "rss_feed_url", "") or "")
        else:
            _write(cfg, {"rss": upd})
        threading.Thread(target=rssfeed.poll, args=(cfg,), daemon=True).start()
        return {"ok": True, "message": msg + f" Wanted checks it every {mins} minutes."}
    if section == "rss_remove":
        from . import rssfeed
        _write(cfg, {"rss": {"feed_url": ""}})
        rssfeed.forget(cfg)
        msg = "RSS feed removed, and the names Wanted remembered from it were deleted."
        if getattr(cfg, "rss_source", "") == "env":
            msg += " The RSS_FEED_URL environment variable is still set, so Wanted keeps using that."
        return {"ok": True, "message": msg}
    if section == "rss_check":
        from . import rssfeed
        st = rssfeed.poll(cfg)
        if st.get("error"):
            return {"ok": False, "error": st["error"]}
        return {"ok": True, "message": f"Checked: {st.get('items', 0)} items in the feed, {st.get('matched', 0)} matched to your shows."}
    if section == "unfinished":
        try:
            days = max(3, min(365, int(body.get("unfinished_days") or 14)))
        except (TypeError, ValueError):
            return {"ok": False, "error": "Use a number of days, like 14."}
        _write(cfg, {"foryou": {"unfinished_days": str(days)}})
        return {"ok": True, "message": f"“Still watching?” asks after {days} days without progress."}
    if section == "media_none":
        _write(cfg, {"media": {"backend": "none"}})
        return {"ok": True, "message": "No media server: Wanted now works from My list and your streaming services."}
    if section == "media_backend":
        b = str(body.get("backend") or "")
        if b not in ("plex", "jellyfin", "none"):
            return {"ok": False, "error": "Pick Plex, Jellyfin, or No media server."}
        _write(cfg, {"media": {"backend": b}})
        return {"ok": True, "message": "Saved."}
    if section == "import_ratings":
        on = _bool(body.get("import_ratings", getattr(cfg, "import_ratings", True)))
        if not on:
            from .db import db as _db
            from . import ratings_import as RI
            with RI.IMPORT_LOCK:   # an import already under way waits, then sees "off"
                _write(cfg, {"foryou": {"import_ratings": "false"}})
                with _db() as conn:
                    RI.clear_all(conn)
            return {"ok": True, "message": "Rating import is off. Imported ratings were removed; your own ratings in Wanted stay."}
        _write(cfg, {"foryou": {"import_ratings": "true"}})
        return {"ok": True, "message": "Rating import is on. Ratings are read on the next Refresh (never written back)."}
    if section == "tmdb":
        value = configwrite.clean_value(body.get("value") or "")
        country = configwrite.clean_value(body.get("country", cfg.tmdb_country)).upper() or "US"
        if not re.fullmatch(r"[A-Z]{2}", country):
            return {"ok": False, "error": "Country should be a two-letter code like US."}
        upd = {"country": country}
        msg = "TMDB settings saved."
        if value:
            res = test_tmdb(cfg, value)
            if not res["ok"]:
                return {"ok": False, "error": res["error"]}
            upd.update({"read_token": value if res["kind"] == "read_token" else "",
                        "api_key": value if res["kind"] == "api_key" else ""})
            msg = res["detail"] + " Saved."
        _write(cfg, {"tmdb": upd})
        out = {"ok": True, "message": msg, "offer_movies": bool(value)}
        if cfg.tmdb_source == "env":
            out["message"] += " Note: the TMDB_TOKEN environment variable is set and is used instead."
        return out
    if section == "tmdb_remove":
        _write(cfg, {"tmdb": {"read_token": "", "api_key": ""}})
        msg = "TMDB key removed."
        if cfg.tmdb_source == "env":
            msg += " The TMDB_TOKEN environment variable is still set, so Movies keeps using that."
        return {"ok": True, "message": msg}
    if section == "plex_token_remove":
        _write(cfg, {"plex": {"token": ""}})
        return {"ok": True, "message": "Plex token removed."}
    if section == "qbit_password_remove":
        _write(cfg, {"qbittorrent": {"password": ""}})
        return {"ok": True, "message": "qBittorrent password removed."}
    if section == "refresh":
        from .autosched import parse_daily_refresh, resolve_tz
        daily = configwrite.clean_value(body.get("daily_refresh", cfg.daily_refresh)).lower() or "off"
        if daily not in ("off", "none", "disabled") and not parse_daily_refresh(daily):
            return {"ok": False, "error": "Use a 24-hour time like 02:00, or turn the daily refresh off."}
        tz = configwrite.clean_value(body.get("timezone", cfg.timezone)) or "America/Chicago"
        _tz, named = resolve_tz(tz)
        if not named:
            return {"ok": False, "error": f"“{tz}” isn’t a time zone this computer knows. Try America/Chicago."}
        try:
            hours = float(body.get("interval_hours", cfg.interval_hours) or 0)
        except (TypeError, ValueError):
            return {"ok": False, "error": "Extra refresh hours should be a number (0 for off)."}
        if not math.isfinite(hours) or hours < 0 or hours > 168:
            return {"ok": False, "error": "Extra refresh hours should be between 0 and 168."}
        _write(cfg, {"refresh": {"daily_refresh": "off" if daily in ("none", "disabled") else daily,
                                 "timezone": tz, "interval_hours": f"{hours:g}"}})
        return {"ok": True, "message": "Refresh schedule saved. It applies right away."}
    if section == "schedule":
        cc = configwrite.clean_value(body.get("schedule_country", cfg.schedule_country)).upper() or "US"
        if not re.fullmatch(r"[A-Z]{2}", cc):
            return {"ok": False, "error": "Country should be a two-letter code like US or CA."}
        imgs = _bool(body.get("schedule_images", cfg.schedule_images))
        _write(cfg, {"refresh": {"schedule_country": cc, "schedule_images": "true" if imgs else "false"}})
        return {"ok": True, "message": "Schedule settings saved. Reopen All airing this week to reload it."}
    if section == "sharing":
        fam = _bool(body.get("family_mode", cfg.family_mode))
        host = configwrite.clean_value(body.get("host", cfg.host))
        if host not in ("127.0.0.1", "0.0.0.0"):
            return {"ok": False, "error": "Pick “This computer only” or “Home network + Tailscale”."}
        try:
            port = int(body.get("port", cfg.port))
        except (TypeError, ValueError):
            return {"ok": False, "error": "The port should be a number like 8787."}
        if not 1024 <= port <= 65535:
            return {"ok": False, "error": "Pick a port between 1024 and 65535 (8787 is the default)."}
        if port != (getattr(cfg, "running", {}) or {}).get("port") and not _port_free(host, port):
            return {"ok": False, "error": f"Port {port} is already in use by another program. Pick a different one."}
        auto = _bool(body.get("auto_track_requests", cfg.auto_track_requests))
        if host == "0.0.0.0" and not fam and getattr(cfg, "require_sign_in", True):
            note = " Because Wanted is shared on your network, sign-in with a name and PIN stays on."
        elif host == "0.0.0.0" and not fam:
            note = " Anyone on your home network can open it without signing in — turn on family sharing to require names and PINs."
        else:
            note = ""
        _write(cfg, {"server": {"family_mode": "true" if fam else "false", "host": host, "port": str(port),
                                "auto_track_requests": "true" if auto else "false"}})
        rn = running_restart_needed(cfg)
        msg = "Sharing settings saved." + note
        if rn["restart_needed"]:
            msg += " Restart the app to apply. To restart, " + RESTART_HOW + "."
        return dict({"ok": True, "message": msg}, **rn)
    if section == "localname":
        on = _bool(body.get("local_name", getattr(cfg, "local_name", False)))
        _write(cfg, {"server": {"local_name": "true" if on else "false"}})
        lan = ((getattr(cfg, "running", {}) or {}).get("host") or cfg.host) in ("0.0.0.0", "")
        if on and not lan:
            return {"ok": True, "apply_localname": True,
                    "message": "Saved. wanted.local starts once “Home network + Tailscale” is on and the app has restarted."}
        return {"ok": True, "apply_localname": True,
                "message": "wanted.local is on." if on else "wanted.local is off."}
    if section == "look":
        th = configwrite.clean_value(body.get("theme", getattr(cfg, "theme", "auto"))).lower()
        if th not in ("auto", "dark", "light"):
            return {"ok": False, "error": "Pick Auto, Dark, or Light."}
        _write(cfg, {"server": {"theme": th}})
        return {"ok": True, "message": "Theme saved for everyone. Each person can still switch on their own device."}
    raise ValueError("Unknown settings section.")


def _port_free(host: str, port: int) -> bool:
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((host, port))
        return True
    except OSError:
        return False
    finally:
        s.close()


# ---------------------------------------------------------------------------
# restart
# ---------------------------------------------------------------------------
def can_restart() -> bool:
    return os.name in ("posix", "nt")


def _restart_argv() -> list:
    # The Windows app (and any frozen build) is its own executable: argv[0] is
    # Wanted.exe itself, so don't pass it twice.
    if getattr(sys, "frozen", False):
        return [sys.executable] + sys.argv[1:]
    return [sys.executable] + list(sys.argv)


def restart_soon(delay: float = 0.6) -> None:
    """Start a fresh copy of the app.

    On Linux/macOS/Docker the process replaces itself (same PID, so systemd and
    Docker keep tracking it); sockets are closed on exec, so the port is freed.
    On Windows exec isn't a real replacement, so start a new copy in the same
    window and exit; the new copy waits for the port to free up (see serve)."""
    def go():
        time.sleep(delay)
        try:
            sys.stdout.flush()
            sys.stderr.flush()
        except Exception:
            pass
        argv = _restart_argv()
        try:   # exec and os._exit skip atexit: withdraw the wanted.local announcements first
            from . import localname
            localname.stop()
        except Exception:
            pass
        if os.name == "nt":
            import subprocess
            env = dict(os.environ, WANTED_RESTARTED="1")
            # Inherit this window's output so the new copy prints into the same window.
            subprocess.Popen(argv, env=env, close_fds=False)
            os._exit(0)
        os.execv(argv[0], argv)
    threading.Thread(target=go, daemon=True).start()
