"""Load config.ini. Tokens may come from the environment instead of the file."""
from __future__ import annotations

import configparser
import os
import math
import re
import sys
import threading
from pathlib import Path

from .util import parse_ignore_line


DOWNLOAD_CLIENTS = ("none", "qbittorrent", "transmission", "deluge", "sabnzbd", "nzbget")
DEFAULT_URLS = {"transmission": "http://127.0.0.1:9091", "deluge": "http://127.0.0.1:8112",
                "sabnzbd": "http://127.0.0.1:8080", "nzbget": "http://127.0.0.1:6789"}


# Held while a Settings save swaps in new values, so a request never pairs one
# server's address with another server's credential.
LIVE_LOCK = threading.Lock()


def plex_pair(cfg) -> tuple:
    """(url, token) for Plex, read together."""
    with LIVE_LOCK:
        return (getattr(cfg, "plex_url", "") or ""), (getattr(cfg, "plex_token", "") or "")


def _warn(msg: str) -> None:
    try:
        print(f"Warning: {msg}", file=sys.stderr)
    except Exception:
        pass


def _num(g, sec, key, default, kind=float, lo=None, hi=None):
    """Read a number from config.ini; a bad value falls back to the default with a warning
    (naming only the section and key, never the value)."""
    raw = g(sec, key, str(default)) or str(default)
    try:
        val = kind(raw)
        if isinstance(val, float) and not math.isfinite(val):
            raise ValueError
    except (TypeError, ValueError):
        _warn(f"[{sec}] {key} in config.ini isn’t a valid number, so the default ({default}) is used.")
        return default
    if lo is not None and val < lo:
        val = lo
    if hi is not None and val > hi:
        val = hi
    return val


def is_loopback(host: str) -> bool:
    return (host or "").strip().lower() in ("127.0.0.1", "localhost", "::1")


def _url_secret(url: str) -> str:
    """The part of a feed address after the host (where private keys live)."""
    m = re.match(r"^[a-z]+://[^/?#]+(.*)$", url or "", re.I)
    return m.group(1) if m and len(m.group(1)) >= 6 else ""


class Config:
    def __init__(self, path: Path):
        self.path = path
        cfg = configparser.ConfigParser(interpolation=None)
        if path.exists():
            cfg.read(path, encoding="utf-8")

        def g(sec, key, default=""):
            if not cfg.has_section(sec):
                return default
            return cfg.get(sec, key, fallback=default).strip()

        self.host = g("server", "host", "127.0.0.1") or "127.0.0.1"
        try:
            self.port = int(g("server", "port", "8787") or "8787")
        except ValueError:
            self.port = 8787
        self.family_mode = g("server", "family_mode", "false").lower() in ("1", "true", "yes", "on")
        # Family mode: a member's request tracks the show right away (admin can Untrack).
        self.auto_track_requests = g("server", "auto_track_requests", "true").lower() in ("1", "true", "yes", "on")
        # Announce the app as wanted.local on the home network (mDNS), and also answer on port 80 when allowed.
        self.local_name = g("server", "local_name", "false").lower() in ("1", "true", "yes", "on")
        # Look: auto (follow the device), dark, or light.
        th = (g("server", "theme", "auto") or "auto").lower()
        self.theme = th if th in ("auto", "dark", "light") else "auto"

        self.plex_url = g("plex", "url", "http://127.0.0.1:32400").rstrip("/")
        self.plex_token = g("plex", "token") or os.environ.get("PLEX_TOKEN", "")
        self.plex_token_source = "config" if g("plex", "token") else ("env" if self.plex_token else "")
        self.plex_connect_ip = g("plex", "connect_ip") or os.environ.get("PLEX_CONNECT_IP", "")
        libs = g("plex", "libraries", "TV Shows, Murder TV")
        self.libraries = [x.strip() for x in libs.split(",") if x.strip()]

        # Media server: plex (default, so older config.ini files work unchanged) or jellyfin.
        mb = (g("media", "backend", "plex") or "plex").lower()
        # "none" = no media server: streaming/cable only, with a manual "My shows" list.
        self.media_backend = mb if mb in ("plex", "jellyfin", "none") else "plex"
        self.jellyfin_url = g("jellyfin", "url", "http://127.0.0.1:8096").rstrip("/")
        self.jellyfin_api_key = g("jellyfin", "api_key") or os.environ.get("JELLYFIN_API_KEY", "")
        self.jellyfin_api_key_source = "config" if g("jellyfin", "api_key") else ("env" if self.jellyfin_api_key else "")
        self.jellyfin_user = g("jellyfin", "user", "")
        jl = g("jellyfin", "libraries", "")
        self.jellyfin_libraries = [x.strip() for x in jl.split(",") if x.strip()]
        jml = g("jellyfin", "movie_libraries", "")
        self.jellyfin_movie_libraries = [x.strip() for x in jml.split(",") if x.strip()]

        # Download client (read-only status). Without a [downloads] section this is
        # qbittorrent, and [qbittorrent] enabled = … still decides whether it's used.
        dc = (g("downloads", "client", "qbittorrent") or "qbittorrent").lower()
        self.download_client = dc if dc in DOWNLOAD_CLIENTS else "qbittorrent"
        for c in ("transmission", "deluge", "sabnzbd", "nzbget"):
            setattr(self, f"{c}_url", g(c, "url", DEFAULT_URLS[c]).rstrip("/"))
            setattr(self, f"{c}_username", g(c, "username", ""))
            pw = g(c, "password") or os.environ.get(f"{c.upper()}_PASSWORD", "")
            setattr(self, f"{c}_password", pw)
            setattr(self, f"{c}_password_source", "config" if g(c, "password") else ("env" if pw else ""))
        self.sabnzbd_api_key = g("sabnzbd", "api_key") or os.environ.get("SABNZBD_API_KEY", "")
        self.sabnzbd_api_key_source = "config" if g("sabnzbd", "api_key") else ("env" if self.sabnzbd_api_key else "")

        # Read star ratings from Plex/Jellyfin (read-only; Wanted never writes them back).
        # My streaming services (works with any backend): TMDB provider ids, plus cable/antenna.
        sv = g("streaming", "services", "")
        self.streaming_services = [int(x) for x in re.findall(r"\d+", sv)][:40]
        self.streaming_cable = g("streaming", "cable", "false").lower() in ("1", "true", "yes", "on")
        self.streaming_region = (g("streaming", "region", "") or "US").upper()[:2]
        self.import_ratings = g("foryou", "import_ratings", "true").lower() in ("1", "true", "yes", "on")
        # "Still watching?" after this many days with no progress on a started show.
        try:
            self.unfinished_days = max(3, min(365, int(g("foryou", "unfinished_days", "14") or "14")))
        except ValueError:
            self.unfinished_days = 14

        # Privacy / sharing extras.
        # Only an explicit "off" value turns sign-in off; a typo keeps it on.
        self.require_sign_in = g("server", "require_sign_in", "true").lower() not in ("0", "false", "no", "off")
        # The support link is fixed (util.SUPPORT_URL). An old [server] donate_url line is simply ignored.

        self.qbit_enabled = g("qbittorrent", "enabled", "true").lower() in ("1", "true", "yes", "on")
        self.qbit_url = g("qbittorrent", "url", "http://127.0.0.1:8080").rstrip("/")
        self.qbit_user = g("qbittorrent", "username", "admin")
        self.qbit_password = g("qbittorrent", "password") or os.environ.get("QBIT_PASSWORD", "")
        self.qbit_password_source = "config" if g("qbittorrent", "password") else ("env" if self.qbit_password else "")

        self.years = _num(g, "refresh", "years", 2, int, lo=0)
        self.days = _num(g, "refresh", "days", 28, int, lo=0)
        self.interval_hours = _num(g, "refresh", "interval_hours", 0.0, float, lo=0.0, hi=168.0)
        # Daily auto-refresh. "02:00", or blank/off to disable. DST-aware via timezone.
        self.daily_refresh = g("refresh", "daily_refresh", "02:00")
        self.timezone = g("refresh", "timezone", "America/Chicago") or "America/Chicago"
        self.tvmaze_ttl_hours = _num(g, "refresh", "tvmaze_ttl_hours", 24.0, float, lo=0.0)
        self.tvmaze_delay = _num(g, "refresh", "tvmaze_delay_seconds", 0.5, float, lo=0.0)
        self.use_tvmaze_images = g("refresh", "use_tvmaze_images", "false").lower() in ("1", "true", "yes", "on")
        self.schedule_country = g("refresh", "schedule_country", "US") or "US"
        self.schedule_images = g("refresh", "schedule_images", "true").lower() in ("1", "true", "yes", "on")

        # Optional: Plex movie libraries for the Movies tab (blank = every movie library).
        mlibs = g("plex", "movie_libraries", "")
        self.movie_libraries = [x.strip() for x in mlibs.split(",") if x.strip()]

        # Optional TMDB access for movie collections. Either the v4 "API Read
        # Access Token" (sent as a Bearer header) or the older v3 API key.
        # TMDB_TOKEN in the environment overrides config.ini (handy for testing).
        self.tmdb_read_token = g("tmdb", "read_token", "")
        self.tmdb_api_key = g("tmdb", "api_key", "")
        env_tok = os.environ.get("TMDB_TOKEN", "").strip()
        self.tmdb_source = "config" if (self.tmdb_read_token or self.tmdb_api_key) else ""
        if env_tok:
            self.tmdb_source = "env"
            if re.fullmatch(r"[0-9a-fA-F]{32}", env_tok):
                self.tmdb_api_key, self.tmdb_read_token = env_tok, ""
            else:
                self.tmdb_read_token, self.tmdb_api_key = env_tok, ""
        self.tmdb_country = (g("tmdb", "country", "US") or "US").upper()
        self.tmdb_enabled = g("tmdb", "enabled", "true").lower() in ("1", "true", "yes", "on")

        # Optional RSS feed (read-only): marks missing episodes "In RSS" or "Too new".
        # The address usually holds a private key, so it's treated like a password.
        self.rss_feed_url = g("rss", "feed_url") or os.environ.get("RSS_FEED_URL", "")
        self.rss_source = "config" if g("rss", "feed_url") else ("env" if self.rss_feed_url else "")
        try:
            self.rss_minutes = max(5, min(1440, int(g("rss", "check_minutes", "15") or "15")))
        except ValueError:
            self.rss_minutes = 15

        raw = cfg.get("ignore", "episodes", fallback="") if cfg.has_section("ignore") else ""
        self.seed_ignores = []
        for line in raw.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            for part in re.split(r"[;|]", line):
                parsed = parse_ignore_line(part)
                if parsed:
                    self.seed_ignores.append(parsed)

        self.no_qbit = False
        self.cli_overrides = {}
        self.family_mode_config = self.family_mode
        self.apply_sign_in_rule()

    def apply_sign_in_rule(self) -> None:
        """Sign-in is required whenever the app listens beyond this computer (unless turned off)."""
        base = getattr(self, "family_mode_config", self.family_mode)
        self.sign_in_forced = bool(self.require_sign_in and not base and not is_loopback(self.host))
        self.family_mode = bool(base or self.sign_in_forced)

    # -- helpers used by Settings, health, privacy --------------------------
    def media_label(self) -> str:
        if self.media_backend == "none":
            return "No media server"
        return "Jellyfin" if self.media_backend == "jellyfin" else "Plex"

    def media_ready(self) -> bool:
        if self.media_backend == "none":
            return True
        if self.media_backend == "jellyfin":
            return bool(self.jellyfin_url and self.jellyfin_api_key)
        return bool(self.plex_token)

    def downloads_active(self) -> bool:
        if self.no_qbit and self.download_client == "qbittorrent":
            return False
        if self.download_client == "none":
            return False
        if self.download_client == "qbittorrent":
            return bool(self.qbit_enabled)
        return True

    def secret_values(self) -> list:
        """Every secret this config holds, for redaction checks. Never send these anywhere."""
        vals = [self.plex_token, self.qbit_password, self.jellyfin_api_key, self.tmdb_read_token,
                self.tmdb_api_key, self.sabnzbd_api_key, os.environ.get("PLEX_TOKEN", ""),
                os.environ.get("TMDB_TOKEN", ""), self.rss_feed_url, _url_secret(self.rss_feed_url)]
        vals += [getattr(self, f"{c}_password", "") for c in ("transmission", "deluge", "sabnzbd", "nzbget")]
        return [v for v in dict.fromkeys(vals) if v]

    # Settings that the running app can pick up without a restart.
    LIVE = (
        "auto_track_requests", "local_name", "theme", "plex_url", "plex_token", "plex_token_source", "plex_connect_ip", "libraries",
        "movie_libraries", "qbit_enabled", "qbit_url", "qbit_user", "qbit_password", "qbit_password_source",
        "daily_refresh", "timezone", "interval_hours", "schedule_country", "schedule_images",
        "tmdb_read_token", "tmdb_api_key", "tmdb_source", "tmdb_country", "tmdb_enabled",
        "media_backend", "jellyfin_url", "jellyfin_api_key", "jellyfin_api_key_source", "jellyfin_user",
        "jellyfin_libraries", "jellyfin_movie_libraries", "download_client",
        "transmission_url", "transmission_username", "transmission_password", "transmission_password_source",
        "deluge_url", "deluge_username", "deluge_password", "deluge_password_source",
        "sabnzbd_url", "sabnzbd_username", "sabnzbd_password", "sabnzbd_password_source",
        "sabnzbd_api_key", "sabnzbd_api_key_source",
        "nzbget_url", "nzbget_username", "nzbget_password", "nzbget_password_source",
        "rss_feed_url", "rss_source", "rss_minutes",
        "import_ratings", "unfinished_days", "streaming_services", "streaming_cable", "streaming_region",
    )
    RESTART = ("host", "port", "family_mode")

    def reload_live(self) -> None:
        """Re-read config.ini and apply everything that doesn't need a restart."""
        fresh = Config(self.path)
        with LIVE_LOCK:
            for name in self.LIVE:
                setattr(self, name, getattr(fresh, name))
            if self.cli_overrides.get("no_qbit"):
                self.qbit_enabled = False

    def file_values(self) -> "Config":
        return Config(self.path)
