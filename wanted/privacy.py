"""What Wanted contacts, in plain words (shown under Settings → Privacy and in PRIVACY.md)."""
from __future__ import annotations

from .httputil import WHY, configured_hosts


def contacted_hosts(cfg) -> list:
    """[{host, purpose, active}] — exactly the hosts the allowlist lets through for this config."""
    out = [{"host": h, "purpose": why, "active": True} for h, why in configured_hosts(cfg).items()]
    tmdb_on = bool(getattr(cfg, "tmdb_enabled", True) and (getattr(cfg, "tmdb_read_token", "") or getattr(cfg, "tmdb_api_key", "")))
    for h in ("api.tvmaze.com", "static.tvmaze.com", "api.themoviedb.org", "image.tmdb.org"):
        active = tmdb_on if h in ("api.themoviedb.org", "image.tmdb.org") else True
        out.append({"host": h, "purpose": WHY[h], "active": active})
    return out


NEVER_SENT = [
    "No telemetry, analytics, crash reports, ads, CDNs, web fonts or outside scripts — every file the page uses comes from this app.",
    "Your browser only ever talks to this app; posters are fetched by the app and cached on this PC.",
    "What you added, what you downloaded, file names and where things came from never leave this PC.",
    "TVmaze and TMDB only see show/movie IDs or titles being looked up — never your library, people, ratings or download client.",
    "Tokens, API keys and passwords stay in config.ini (or environment variables): never shown in the page, logs, exports or error messages.",
    "Download clients are only read (status, progress, finished times). Nothing is ever added, removed, paused or changed.",
    "An RSS feed, if you add one, is only read: Wanted fetches the feed and compares names on this PC. It never downloads a torrent and sends nothing back to the site.",
]


def summary(cfg) -> dict:
    return {
        "hosts": contacted_hosts(cfg),
        "never": NEVER_SENT,
        "require_sign_in": bool(getattr(cfg, "require_sign_in", True)),
        "sign_in_forced": bool(getattr(cfg, "sign_in_forced", False)),
        "headers": ["Content-Security-Policy: default-src 'self'", "Referrer-Policy: no-referrer",
                    "X-Content-Type-Options: nosniff", "frame-ancestors 'none'"],
    }
