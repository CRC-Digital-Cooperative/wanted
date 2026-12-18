"""The one place Wanted makes outbound HTTP requests.

Every opener comes from build_opener(), which adds an allowlist check that runs
before each request (redirects included). Only these hosts can be contacted:

* the configured media server (Plex or Jellyfin)
* the configured download client (qBittorrent, Transmission, Deluge, SABnzbd, NZBGet)
* api.themoviedb.org and image.tmdb.org (only when a TMDB key is set)
* api.tvmaze.com and static.tvmaze.com (TVmaze's own image host)
* the RSS feed's host, only when you add a feed (read-only)

Anything else raises BlockedHost. Never log headers or bodies (they may contain secrets).
"""
from __future__ import annotations

import http.client
import json
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Optional

PUBLIC_HOSTS = ("api.tvmaze.com", "static.tvmaze.com", "api.themoviedb.org", "image.tmdb.org")
WHY = {
    "api.tvmaze.com": "TV show and episode info (titles, air dates, networks). Only show IDs/names are sent.",
    "static.tvmaze.com": "TVmaze poster images for shows that aren’t in your library (cached on this PC).",
    "api.themoviedb.org": "Movie collections, ratings and recommendations (only if you add a TMDB key).",
    "image.tmdb.org": "TMDB poster images (cached on this PC; your browser never contacts TMDB).",
}

_ACTIVE_CFG = None


class BlockedHost(RuntimeError):
    """Raised for any request to a host that isn't on the allowlist."""


def register_config(cfg) -> None:
    """Remember the running config so openers made without one still know the configured hosts."""
    global _ACTIVE_CFG
    _ACTIVE_CFG = cfg


def _host(url: str) -> str:
    try:
        return (urllib.parse.urlparse(url or "").hostname or "").lower().rstrip(".")
    except ValueError:
        return ""


def configured_hosts(cfg) -> dict:
    """{host: purpose} for the hosts this config points at (media server + download client)."""
    out = {}
    if cfg is None:
        return out
    backend = getattr(cfg, "media_backend", "plex") or "plex"
    if backend == "none":
        pass
    elif backend == "jellyfin":
        h = _host(getattr(cfg, "jellyfin_url", ""))
        if h:
            out[h] = "Your Jellyfin server (read-only: library, watch history, posters)."
    else:
        h = _host(getattr(cfg, "plex_url", ""))
        if h:
            out[h] = "Your Plex server (read-only: library, watch history, posters)."
    client = getattr(cfg, "download_client", "qbittorrent") or "none"
    url = ""
    if client == "qbittorrent" and getattr(cfg, "qbit_enabled", True) and not getattr(cfg, "no_qbit", False):
        url = getattr(cfg, "qbit_url", "")
    elif client in ("transmission", "deluge", "sabnzbd", "nzbget"):
        url = getattr(cfg, f"{client}_url", "")
    h = _host(url)
    if h:
        out.setdefault(h, f"Your download client ({CLIENT_LABELS.get(client, client)}; read-only status).")
    h = _host(getattr(cfg, "rss_feed_url", ""))
    if h:
        out.setdefault(h, "Your RSS feed (read-only: Wanted only downloads the feed’s list of names. "
                          "It never downloads torrents or sends anything about you or your library).")
    return out


CLIENT_LABELS = {"none": "None", "qbittorrent": "qBittorrent", "transmission": "Transmission",
                 "deluge": "Deluge", "sabnzbd": "SABnzbd", "nzbget": "NZBGet"}


def allowed_hosts(cfg=None) -> set:
    hosts = set(PUBLIC_HOSTS)
    for c in (cfg, _ACTIVE_CFG):
        hosts |= set(configured_hosts(c))
    return hosts


def check_url(url: str, cfg=None) -> None:
    u = urllib.parse.urlparse(url or "")
    if u.scheme not in ("http", "https"):
        raise BlockedHost("Only http and https requests are allowed.")
    host = _host(url)
    if not host or host not in allowed_hosts(cfg):
        raise BlockedHost(f"Blocked a request to {host or 'an unknown host'}: it isn’t on Wanted’s allowlist.")


class AllowlistHandler(urllib.request.BaseHandler):
    handler_order = 100   # before everything else, for every request and redirect

    def __init__(self, cfg=None):
        self.cfg = cfg

    def _check(self, req):
        check_url(req.full_url, self.cfg)
        return req

    http_request = _check
    https_request = _check

    def unknown_open(self, req):
        raise BlockedHost("Only http and https requests are allowed.")


_CRED_HEADERS = {"x-plex-token", "x-emby-token", "authorization", "cookie", "x-api-key"}


class AllowlistRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Checks every redirect target against the allowlist (so ftp:// or an unlisted host is
    refused before any connection), and drops credentials when a redirect leaves the
    original host or goes from https to http."""

    def __init__(self, cfg=None):
        self.cfg = cfg

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        check_url(newurl, self.cfg)
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None:
            old, dst = urllib.parse.urlparse(req.full_url), urllib.parse.urlparse(newurl)
            downgrade = old.scheme == "https" and dst.scheme != "https"
            moved = (old.hostname or "").lower() != (dst.hostname or "").lower()
            if downgrade or moved:
                for k in list(new.headers):
                    if k.lower() in _CRED_HEADERS:
                        del new.headers[k]
                for k in list(new.unredirected_hdrs):
                    if k.lower() in _CRED_HEADERS:
                        del new.unredirected_hdrs[k]
        return new


class IPHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host, dest_ip, dest_port, **kwargs):
        self._dest_ip = dest_ip
        self._dest_port = dest_port
        super().__init__(host, **kwargs)

    def connect(self):
        self.sock = socket.create_connection((self._dest_ip, self._dest_port), self.timeout)
        ctx = self._context or ssl.create_default_context()
        self.sock = ctx.wrap_socket(self.sock, server_hostname=self.host)


class IPHandler(urllib.request.HTTPSHandler):
    def __init__(self, dest_ip, dest_port, **kwargs):
        self._dest_ip = dest_ip
        self._dest_port = dest_port
        super().__init__(**kwargs)

    def https_open(self, req):
        dest_ip, dest_port = self._dest_ip, self._dest_port

        def conn(host, **kwargs):
            hostname = host.split(":")[0]
            return IPHTTPSConnection(hostname, dest_ip, dest_port, **kwargs)

        return self.do_open(conn, req)


def build_opener(cfg=None, *handlers, cookie_jar=None):
    """The only way to get an opener. Adds the allowlist and a normal TLS context."""
    hs = [AllowlistHandler(cfg), AllowlistRedirectHandler(cfg)]
    if cookie_jar is not None:
        hs.append(urllib.request.HTTPCookieProcessor(cookie_jar))
    hs.extend(handlers)
    if not any(isinstance(h, urllib.request.HTTPSHandler) for h in hs):
        hs.append(urllib.request.HTTPSHandler(context=ssl.create_default_context()))
    return urllib.request.build_opener(*hs)


def opener_for(cfg, cookie_jar=None):
    """Opener for the Plex server (honours connect_ip for plex.direct addresses)."""
    handlers = []
    if getattr(cfg, "plex_connect_ip", "") and (getattr(cfg, "media_backend", "plex") or "plex") == "plex":
        parsed = urllib.parse.urlparse(cfg.plex_url)
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        handlers.append(IPHandler(cfg.plex_connect_ip, port, context=ssl.create_default_context()))
    return build_opener(cfg, *handlers, cookie_jar=cookie_jar)


def http_json(url, opener, headers, timeout=60, retries=4, data=None, method=None, cfg=None):
    check_url(url, cfg if cfg is not None else _opener_cfg(opener))
    last = None
    for i in range(retries):
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with opener.open(req, timeout=timeout) as resp:
                raw = resp.read()
                if not raw:
                    return resp.status, None
                try:
                    return resp.status, json.loads(raw.decode())
                except json.JSONDecodeError:
                    return resp.status, raw.decode(errors="replace")
        except BlockedHost:
            raise
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return 404, None
            if e.code in (401, 403, 409):
                raise
            last = e
            time.sleep(0.6 * (i + 1))
        except Exception as e:
            last = e
            time.sleep(0.6 * (i + 1))
    path = urllib.parse.urlparse(url).path
    raise RuntimeError(f"request failed for {path}: {type(last).__name__}")


def _opener_cfg(opener):
    for h in getattr(opener, "handlers", []):
        if isinstance(h, AllowlistHandler):
            return h.cfg
    return None


def fetch_bytes(url, opener, headers=None, timeout=30, max_bytes=8_000_000) -> Optional[bytes]:
    """GET raw bytes (posters). Allowlisted like everything else; None on any failure."""
    try:
        check_url(url, _opener_cfg(opener))
        req = urllib.request.Request(url, headers=headers or {})
        with opener.open(req, timeout=timeout) as resp:
            return resp.read(max_bytes + 1)[:max_bytes]
    except Exception:
        return None


class RedactingStream:
    """Wraps stdout/stderr so a secret can never reach the log, even inside a traceback."""

    def __init__(self, stream, secrets_fn):
        self._s = stream
        self._fn = secrets_fn

    def write(self, text):
        try:
            for v in self._fn() or []:
                if v and len(v) >= 6 and v in text:
                    text = text.replace(v, "…")
        except Exception:
            pass
        return self._s.write(text)

    def __getattr__(self, name):
        return getattr(self._s, name)
