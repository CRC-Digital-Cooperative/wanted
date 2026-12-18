"""Local HTTP dashboard. Binds to 127.0.0.1 by default. No telemetry.

Single-user mode (family_mode = false) needs no login. Family mode adds
name + optional PIN sign-in, an admin, members who can request shows, and
a Requests tab for the admin.
"""
from __future__ import annotations

import html
import http.server
import json
import os
import re
import secrets as _secrets
import sys
import threading
import time
import traceback
from datetime import datetime, timezone
import urllib.parse
from http.server import ThreadingHTTPServer
from typing import Optional

from . import auth
from . import routes1203 as R1203
from . import family as F
from . import health
from . import refresh as R
from . import whatson, whatsnew
from .paths import RESTART_HOW, runtime
from .db import DATA_DIR, TEMPLATE, db, SecretKeyError, household_uid, load_secret, meta_get
from .util import APP_VERSION, ISSUES_LABEL, ISSUES_URL, SUPPORT_LABEL, SUPPORT_URL
from . import autosched
from . import movies as M
from . import tmdb as TM
from . import settings as S
from . import foryou as FY

FRIENDLY = {
    "not_found": "The app needs a restart. To restart, " + RESTART_HOW + ".",
    "login_required": "Please sign in again.",
    "forbidden": "Only the admin can do that.",
    "bad_request": "Something was missing from that request. Reload the page and try again.",
    "server_error": "Something went wrong on the app. Try again, and if it keeps happening restart it. To restart, " + RESTART_HOW + ".",
    "rate_limited": "Too many wrong PINs. Wait a minute and try again.",
    "bad_login": "That PIN didn’t match. Try again.",
}


MANIFEST = {
    "name": "Wanted",
    "short_name": "Wanted",
    "description": "What’s missing from Plex, this week’s episodes, and picks for the family.",
    "start_url": "/",
    "scope": "/",
    "display": "standalone",
    "background_color": "#111827",
    "theme_color": "#111827",
    "icons": [
        {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png"},
        {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png"},
        {"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml"},
    ],
}


class ApiError(Exception):
    def __init__(self, code: str, status: int = 400, message: Optional[str] = None):
        super().__init__(code)
        self.code = code
        self.status = status
        self.message = message or FRIENDLY.get(code) or "Something went wrong."


def _created_after(created_at, issued_ts) -> bool:
    """True when a person row was made after a session was issued (allowing a little clock slack)."""
    try:
        made = datetime.fromisoformat(str(created_at or "").replace("Z", "+00:00"))
        if made.tzinfo is None:
            made = made.replace(tzinfo=timezone.utc)
        return made.timestamp() > float(issued_ts) + 5
    except (ValueError, TypeError):
        return False


def _int(v, field="id") -> int:
    try:
        n = int(v)
    except (TypeError, ValueError):
        raise ApiError("bad_request", 400)
    if n <= 0:
        raise ApiError("bad_request", 400)
    return n


def _member_status(snap: dict) -> dict:
    """Members see green/red lights only: no error text, timings, or warnings."""
    out = dict(snap)
    conns = out.get("connections")
    if isinstance(conns, dict):
        clean = {"checked_at": conns.get("checked_at", "")}
        for key in ("plex", "qbittorrent", "tvmaze"):
            c = conns.get(key) or {}
            clean[key] = {"state": c.get("state", "unknown"), "label": c.get("label", key)}
        out["connections"] = clean
    if out.get("error"):
        out["message"] = ""
    out["error"] = ""
    out["library_warning"] = ""
    return out


def csp(nonce: str = "") -> str:
    """Nothing loads from outside this app. Inline <script>/<style> blocks need this response's nonce."""
    script = f"'self' 'nonce-{nonce}'" if nonce else "'self'"
    return ("default-src 'self'; "
            f"script-src {script}; "
            "style-src 'self' 'unsafe-inline'; "     # style="" attributes only; no outside stylesheets
            "img-src 'self' data: blob:; font-src 'self'; connect-src 'self'; manifest-src 'self'; "
            "media-src 'none'; object-src 'none'; worker-src 'self'; base-uri 'none'; "
            "form-action 'self'; frame-src 'none'; frame-ancestors 'none'")


KEEP_RE = re.compile(r"/\*KEEP-PLEX\*/.*?/\*END-KEEP-PLEX\*/", re.S)
PLEX_WORD_RE = re.compile(r"(?<![\w-])Plex(?![\w-])")


def brand_page(page: str, label: str) -> str:
    """Show “Jellyfin” instead of “Plex” in the page text when Jellyfin is the media server.
    Plex-only settings (inside KEEP-PLEX markers) keep their wording."""
    if label == "Plex":
        return page.replace("/*KEEP-PLEX*/", "").replace("/*END-KEEP-PLEX*/", "")
    keep = []

    def stash(m):
        keep.append(m.group(0))
        return f"\x00KEEP{len(keep) - 1}\x00"
    page = KEEP_RE.sub(stash, page)
    page = PLEX_WORD_RE.sub(label, page)
    page = re.sub(r"\x00KEEP(\d+)\x00", lambda m: keep[int(m.group(1))], page)
    return page.replace("/*KEEP-PLEX*/", "").replace("/*END-KEEP-PLEX*/", "")


def _download_label(cfg) -> str:
    try:
        from . import downloaders
        return downloaders.label(cfg) if cfg.downloads_active() else ""
    except Exception:
        return "qBittorrent"


def app_info(cfg) -> dict:
    """What 'Copy app info' puts on the clipboard: version and the *kinds* of server/client only.
    Never hosts, addresses, tokens, user names, titles or counts."""
    backend = getattr(cfg, "media_backend", "plex")
    media = {"plex": "Plex", "jellyfin": "Jellyfin", "none": "No media server"}.get(backend, "Plex")
    try:
        from . import downloaders
        dl = downloaders.label(cfg) if cfg.downloads_active() else "None"
    except Exception:
        dl = "Unknown"
    if dl not in ("qBittorrent", "Transmission", "Deluge", "SABnzbd", "NZBGet", "None"):
        dl = "Other" if dl else "None"
    return {"version": APP_VERSION, "media": media, "downloads": dl}


def redact_path(text: str) -> str:
    return re.sub(r"/cal/[^\s\"?]*", "/cal/[hidden]", str(text))


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "Wanted"
    sys_version = ""      # don't advertise versions in the Server header

    def log_message(self, fmt, *args):
        # The only secret that can appear in a path is a calendar feed token: never log it.
        sys.stderr.write("%s - %s\n" % (self.address_string(), redact_path(fmt % args)))

    # -- plumbing ---------------------------------------------------------
    @property
    def cfg(self):
        return self.server.cfg  # type: ignore

    @property
    def tv(self):
        return self.server.tv  # type: ignore

    def _common_headers(self):
        self.send_header("X-App-Version", APP_VERSION)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", csp(getattr(self, "_csp_nonce", "")))
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=(), interest-cohort=()")

    def send_error(self, code, message=None, explain=None):
        """Plain, generic error pages: no paths, versions or details echoed back."""
        try:
            body = f"{int(code)} {'Not found' if int(code) == 404 else 'Error'}\n".encode()
            self.send_response(int(code))
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self._common_headers()
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        except Exception:
            pass

    def send_json(self, obj, status=200, set_cookie: Optional[str] = None):
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self._common_headers()
        if set_cookie:
            self.send_header("Set-Cookie", set_cookie)
        self.end_headers()
        self.wfile.write(raw)

    def send_error_json(self, code: str, status: int, message: Optional[str] = None):
        self.send_json({"error": code, "message": message or FRIENDLY.get(code, "Something went wrong.")}, status)

    def send_bytes(self, data: bytes, content_type: str, status=200, filename: Optional[str] = None,
                   cache: Optional[str] = None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache or "no-store")
        self._common_headers()
        if filename:
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.end_headers()
        self.wfile.write(data)

    def send_empty(self, status=404):
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self._common_headers()
        self.end_headers()

    def read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > 1_000_000:
            return {}
        raw = self.rfile.read(length)
        try:
            val = json.loads(raw.decode("utf-8"))
            return val if isinstance(val, dict) else {}
        except Exception:
            return {}

    def _ip(self) -> str:
        return auth.client_ip(self.headers, self.client_address)

    # -- who is asking ----------------------------------------------------
    def current_user(self) -> Optional[dict]:
        if not self.cfg.family_mode:
            return {"id": household_uid(), "name": "Me", "role": "admin", "single": True}
        token = auth.parse_session_cookie(self.headers.get("Cookie") or "")
        got = auth.read_session_full(token, self.server.secret)  # type: ignore
        if not got:
            return None
        uid, issued = got
        with db() as conn:
            row = F.user_row(conn, uid)
        if not row or row["role"] not in F.VISIBLE_ROLES:
            return None
        if _created_after(row["created_at"], issued):
            return None  # signed in before this person existed: it was someone else's session
        return {"id": row["id"], "name": row["name"], "role": row["role"], "single": False}

    def require_user(self) -> dict:
        user = self.current_user()
        if not user:
            raise ApiError("login_required", 401)
        return user

    def require_admin(self) -> dict:
        user = self.require_user()
        if user["role"] != "admin":
            raise ApiError("forbidden", 403)
        return user

    def bootstrap_payload(self, user: Optional[dict]) -> dict:
        out = self._bootstrap_payload(user)
        out["theme"] = getattr(self.cfg, "theme", "auto")
        out["media_label"] = self.cfg.media_label() if hasattr(self.cfg, "media_label") else "Plex"
        out["download_label"] = _download_label(self.cfg)
        out["donate"] = {"url": SUPPORT_URL, "label": SUPPORT_LABEL}
        out["feedback"] = {"url": ISSUES_URL, "label": ISSUES_LABEL}
        out["app_info"] = app_info(self.cfg)
        out["media_backend"] = getattr(self.cfg, "media_backend", "plex")
        out["streaming_on"] = bool(getattr(self.cfg, "streaming_services", None)) or bool(getattr(self.cfg, "streaming_cable", False))
        return out

    def _bootstrap_payload(self, user: Optional[dict]) -> dict:
        cfg = self.cfg
        if cfg.family_mode and F.needs_setup(True):
            return {"family_mode": True, "needs_setup": True, "app_version": APP_VERSION, "user": None}
        if not user:
            return {
                "family_mode": cfg.family_mode, "needs_setup": False, "app_version": APP_VERSION,
                "user": None, "users": F.login_users(),
            }
        # Each page load counts toward "new since your last visit".
        R.note_visit(user["id"])
        payload = R.bootstrap(user["id"], family_mode=cfg.family_mode)
        payload["user"] = {"id": user["id"], "name": user["name"], "role": user["role"]}
        payload["app_version"] = APP_VERSION
        payload["auto_track_requests"] = bool(cfg.family_mode and cfg.auto_track_requests)
        payload["movies_configured"] = TM.configured(cfg)
        payload["ratings"] = FY.my_ratings(user["id"])
        payload["imported_ratings"] = FY.imported_ratings(user["id"])
        if user["role"] == "admin":
            payload["needs_setup_settings"] = S.needs_setup(cfg)
            payload.update(S.running_restart_needed(cfg))
        payload["status"] = _with_schedule(payload.get("status") or {}, cfg)
        if cfg.family_mode and user["role"] == "admin":
            payload["pending_requests"] = F.badge_count(cfg.auto_track_requests)
        if user["role"] != "admin":
            payload["status"] = _member_status(payload.get("status") or {})
            payload["pending_requests"] = 0
        return payload

    # -- dispatch ---------------------------------------------------------
    def do_GET(self):
        self._run(self._dispatch_get)

    def do_POST(self):
        self._run(self._dispatch_post)

    def _run(self, fn):
        try:
            fn()
        except ApiError as e:
            self.send_error_json(e.code, e.status, e.message)
        except PermissionError as e:
            self.send_error_json("forbidden", 403, str(e) or None)
        except ValueError as e:
            # ValueErrors from family/refresh helpers carry plain-English messages.
            self.send_error_json("bad_request", 400, str(e) or None)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            traceback.print_exc()
            try:
                self.send_error_json("server_error", 500)
            except Exception:
                pass

    def _dispatch_get(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)
        cfg, tv = self.cfg, self.tv
        if R1203.handle_get(self, path, qs):
            return

        if path in ("/", "/index.html"):
            user = self.current_user()
            payload = self.bootstrap_payload(user)
            page = TEMPLATE.read_text(encoding="utf-8")
            ml = payload.get("media_label") or "Plex"
            page = brand_page(page, ml if ml in ("Plex", "Jellyfin") else "Plex")
            blob = json.dumps(payload, ensure_ascii=False).replace("<", "\\u003c")
            page = page.replace("__BOOTSTRAP_JSON__", blob)
            page = page.replace("__RESTART_HOW__", html.escape(RESTART_HOW, quote=True))
            page = page.replace("__THEME__", payload.get("theme") or "auto")
            self._csp_nonce = _secrets.token_urlsafe(18)
            page = page.replace("__CSP_NONCE__", self._csp_nonce)
            self.send_bytes(page.encode("utf-8"), "text/html; charset=utf-8")
            return

        if path == "/api/version":
            self.send_json({"app_version": APP_VERSION})
            return

        if path == "/api/bootstrap":
            self.send_json(self.bootstrap_payload(self.current_user()))
            return

        if path == "/api/status":
            user = self.require_user()
            snap = R.STATE.snapshot()
            do_check = (qs.get("check") or ["0"])[0] in ("1", "true", "yes")
            snap["connections"] = health.check_all(cfg, force=True) if do_check else health.cached()
            with db() as conn:
                hid = household_uid(conn)
                last = meta_get(conn, "last_refresh", "")
                if last and not snap.get("last_refresh"):
                    snap["last_refresh"] = last
                snap["shows"] = conn.execute("SELECT COUNT(*) c FROM shows WHERE in_plex=1").fetchone()["c"]
                snap["tracked"] = conn.execute(
                    "SELECT COUNT(*) c FROM picks WHERE user_id=? AND track=1", (hid,)
                ).fetchone()["c"]
                snap["wanted_shows"] = conn.execute("SELECT COUNT(DISTINCT show_id) c FROM wanted").fetchone()["c"]
                snap["wanted_episodes"] = conn.execute("SELECT COUNT(*) c FROM wanted").fetchone()["c"]
                snap["library_warning"] = snap.get("library_warning") or meta_get(conn, "library_warning", "") or ""
                snap["stats"] = R.stats_payload(conn)
            snap["app_version"] = APP_VERSION
            snap = _with_schedule(snap, cfg)
            if cfg.family_mode and user["role"] == "admin":
                snap["pending_requests"] = F.badge_count(cfg.auto_track_requests)
            if user["role"] != "admin":
                snap = _member_status(snap)
            self.send_json(snap)
            return

        if path == "/api/whats-on":
            self.require_user()
            force = (qs.get("force") or qs.get("retry") or ["0"])[0] in ("1", "true", "yes")
            payload = whatson.get_whats_on(cfg, tv, progress=lambda m, **k: None, force=force)
            self.send_json(payload)
            return

        if path == "/api/whats-new":
            self.require_user()
            force = (qs.get("force") or ["0"])[0] in ("1", "true", "yes")
            self.send_json(whatsnew.get(cfg, tv, force=force))
            return

        if path == "/api/tvmaze/search":
            self.require_user()
            q = (qs.get("q") or [""])[0].strip()[:100]
            rows = tv.search_loose(q) if tv and q else []
            whatson._save_image_index([r for r in rows if r.get("tvmaze_id")])
            for r in rows:
                r["has_poster"] = bool(r.pop("image_url", "")) and bool(getattr(cfg, "schedule_images", True))
            self.send_json(rows)
            return

        if path == "/api/requests":
            user = self.require_user()
            if not cfg.family_mode:
                self.send_json([])
                return
            status = (qs.get("status") or [""])[0]
            self.send_json(F.list_requests(user["id"], user["role"], status))
            return

        if path == "/api/movies":
            user = self.require_user()
            self.send_json(M.payload(cfg, user))
            return

        if path == "/api/movies/requests":
            user = self.require_user()
            self.send_json(M.list_requests(user) if cfg.family_mode else [])
            return

        if path.startswith("/api/movies/poster/"):
            self.require_user()
            self._send_image(M.poster_for(cfg, _int(path.rsplit("/", 1)[-1])))
            return

        if path.startswith("/api/movies/plexposter/"):
            self.require_user()
            self._send_image(M.owned_poster(cfg, re.sub(r"[^0-9A-Za-z]", "", path.rsplit("/", 1)[-1])[:64]))
            return

        if path == "/api/myshows":
            user = self.require_user()
            if not cfg.family_mode:
                self.send_json({"shows": [], "movies": [], "days": 14})
                return
            self.send_json(F.my_shows(user["id"]))
            return

        if path == "/api/foryou":
            user = self.require_user()
            raw = (qs.get("members") or [""])[0]
            members = [int(x) for x in raw.split(",") if x.strip().isdigit()][:10]
            kind = (qs.get("kind") or [""])[0]
            try:
                self.send_json(FY.recommendations(cfg, user, members, kind if kind in ("tv", "movie") else ""))
            except TM.TMDBAuthError as e:
                raise ApiError("bad_request", 400, str(e))
            return

        if path == "/api/rate":
            user = self.require_user()
            res = FY.rate_list(user["id"])
            res["ratings"] = FY.ratings_list(user["id"])
            self.send_json(res)
            return

        if path == "/api/discover":
            self.require_user()
            q = {k: (v or [""])[0][:20] for k, v in qs.items()}
            try:
                self.send_json(FY.discover(cfg, q))
            except TM.TMDBAuthError as e:
                raise ApiError("bad_request", 400, str(e))
            return

        if path.startswith("/api/foryou/poster/"):
            self.require_user()
            parts = path.split("/")
            if len(parts) != 6 or parts[4] not in ("tv", "movie"):
                raise ApiError("not_found", 404)
            tid = _int(parts[5])
            pp = FY.poster_path(parts[4], tid)
            poster = TM.TMDB(cfg).poster(f"fy-{parts[4]}-{tid}", pp) if (pp and TM.configured(cfg)) else None
            self._send_image(poster)
            return

        if path == "/api/watchlinks":
            self.require_admin()
            self.send_json({"people": FY.watch_links()})
            return

        if path == "/api/plex/accounts":
            self.require_admin()
            from .mediaserver import list_accounts, label as ms_label
            try:
                self.send_json({"ok": True, "accounts": list_accounts(cfg)})
            except Exception as e:
                self.send_json({"ok": False, "accounts": [], "error": "Couldn’t read " + ms_label(cfg) + " users (" + type(e).__name__ + "). Check the " + ms_label(cfg) + " connection."})
            return

        if path == "/manifest.webmanifest":
            self.send_bytes(json.dumps(MANIFEST).encode("utf-8"), "application/manifest+json", cache="public, max-age=86400")
            return

        if path in ("/icon.svg", "/icon-192.png", "/icon-512.png", "/apple-touch-icon.png"):
            from . import appicon
            if path == "/icon.svg":
                self.send_bytes(appicon.SVG.encode("utf-8"), "image/svg+xml", cache="public, max-age=86400")
            else:
                size = 512 if "512" in path else (180 if "apple" in path else 192)
                self.send_bytes(appicon.png(size, full="apple" in path), "image/png", cache="public, max-age=86400")
            return

        if path == "/api/settings":
            self.require_admin()
            self.send_json(S.public(cfg))
            return

        if path == "/api/people":
            self.require_admin()
            self.send_json(F.list_people())
            return

        if path.startswith("/api/poster/tvmaze/"):
            self.require_user()
            if not getattr(cfg, "schedule_images", True):
                self.send_empty(404)
                return
            tid = _int(path.rsplit("/", 1)[-1])
            if not whatson.image_url_for(tid) and tv:
                data = tv.show(tid) or {}
                img = data.get("image") if isinstance(data.get("image"), dict) else {}
                url = (img or {}).get("medium") or (img or {}).get("original") or ""
                if url:
                    whatson._save_image_index([{"tvmaze_id": tid, "image_url": url}])
            poster = whatson.cached_or_fetch_image(tid)
            self._send_image(poster)
            return

        if path.startswith("/api/poster/"):
            self.require_user()
            show_id = _int(path.rsplit("/", 1)[-1])
            self._send_image(R.cache_poster(cfg, show_id))
            return

        if path in ("/export/wanted.txt", "/wanted.txt"):
            self.require_user()
            p = DATA_DIR / "wanted.txt"
            data = p.read_bytes() if p.exists() else b"No refresh yet.\n"
            self.send_bytes(data, "text/plain; charset=utf-8", filename="wanted.txt")
            return

        if path in ("/export/wanted.csv", "/wanted.csv"):
            self.require_user()
            p = DATA_DIR / "wanted.csv"
            data = p.read_bytes() if p.exists() else b"show,code\n"
            self.send_bytes(data, "text/csv; charset=utf-8", filename="wanted.csv")
            return

        if path == "/favicon.ico":
            self.send_empty(204)
            return

        raise ApiError("not_found", 404)

    def _send_image(self, poster):
        if not poster or not poster.exists():
            self.send_empty(404)
            return
        data = poster.read_bytes()
        ctype = "image/jpeg"
        if data[:8] == b"\x89PNG\r\n\x1a\n":
            ctype = "image/png"
        elif data[:4] == b"GIF8":
            ctype = "image/gif"
        self.send_bytes(data, ctype, cache="private, max-age=86400")

    def _dispatch_post(self):
        path = urllib.parse.urlparse(self.path).path
        cfg, tv = self.cfg, self.tv
        # CSRF guard: browsers can't send a cross-site JSON POST without a
        # CORS preflight, which this server never approves.
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            raise ApiError("bad_request", 415)
        body = self.read_json()
        if R1203.handle_post(self, path, body):
            return

        if path == "/api/whats-new/hide":
            self.require_admin()
            self.send_json({"ok": True, "hidden": whatsnew.set_hidden(str(body.get("kind") or ""), str(body.get("value") or ""),
                                                                      bool(body.get("hidden", True)))})
            return

        # ---- sign-in -----------------------------------------------------
        if path == "/api/setup":
            if not cfg.family_mode or not F.needs_setup(True):
                raise ApiError("forbidden", 403, "Setup is already done. Sign in instead.")
            user = F.create_admin(body.get("name") or "", str(body.get("pin") or ""))
            token = auth.sign_session(user["id"], self.server.secret)  # type: ignore
            self.send_json({"ok": True, "user": user}, set_cookie=auth.session_cookie(token))
            return

        if path == "/api/login":
            if not cfg.family_mode:
                self.send_json({"ok": True})
                return
            ip = self._ip()
            uid = body.get("user_id")
            with db() as conn:
                if uid:
                    row = F.user_row(conn, _int(uid))
                else:
                    row = conn.execute(
                        "SELECT * FROM users WHERE name = ? COLLATE NOCASE", ((body.get("name") or "").strip(),)
                    ).fetchone()
            name_key = str(row["id"]) if row else str(body.get("name") or uid or "")
            ticket = auth.begin_pin_attempt(ip, name_key)
            if ticket is None:
                raise ApiError("rate_limited", 429)
            if not row or row["role"] not in F.VISIBLE_ROLES:
                raise ApiError("bad_login", 401, "Pick your name from the list.")
            if not auth.verify_pin(str(body.get("pin") or ""), row["pin_hash"]):
                raise ApiError("bad_login", 401)
            auth.finish_pin_attempt(ip, name_key, ticket, ok=True)
            token = auth.sign_session(row["id"], self.server.secret)  # type: ignore
            self.send_json({"ok": True, "user": F.public_user(row)}, set_cookie=auth.session_cookie(token))
            return

        if path == "/api/logout":
            self.send_json({"ok": True}, set_cookie=auth.session_cookie("", clear=True))
            return

        user = self.require_user()

        # ---- members and admin ------------------------------------------
        if path == "/api/requests":
            if not cfg.family_mode:
                raise ApiError("forbidden", 403, "Requests are only used when family sharing is on.")
            tid = _int(body.get("tvmaze_id"))
            req = F.create_request(user["id"], tid, str(body.get("note") or ""), tv, cfg=cfg,
                                   auto=bool(getattr(cfg, "auto_track_requests", True)))
            self.send_json({"ok": True, "request": req, "my_requests": F.my_request_states(user["id"])})
            return

        if path == "/api/wanted/seen":
            self.send_json({"ok": True, "new_since": R.mark_wanted_seen(user["id"])})
            return

        if path == "/api/movies/request":
            if not cfg.family_mode:
                raise ApiError("forbidden", 403, "Requests are only used when family sharing is on.")
            req = M.create_request(user, _int(body.get("tmdb_id")), str(body.get("note") or ""),
                                   auto=bool(getattr(cfg, "auto_track_requests", True)))
            self.send_json({"ok": True, "request": req})
            return

        if path == "/api/rate":
            self.send_json({"ok": True, **FY.set_rating(user["id"], str(body.get("kind") or ""), body.get("ref"), body.get("stars"))})
            return

        if path == "/api/rate/skip":
            FY.skip_rating(user["id"], str(body.get("kind") or ""), body.get("ref"), undo=bool(body.get("undo")))
            self.send_json({"ok": True})
            return

        if path == "/api/foryou/hide":
            FY.hide(user["id"], str(body.get("kind") or ""), _int(body.get("tmdb_id")), str(body.get("title") or ""),
                    undo=bool(body.get("undo")))
            self.send_json({"ok": True})
            return

        if path == "/api/foryou/track":
            kind = str(body.get("kind") or "")
            if kind not in ("tv", "movie"):
                raise ApiError("bad_request", 400)
            if user["role"] != "admin" and not cfg.family_mode:
                raise ApiError("forbidden", 403)
            self.send_json(FY.track(cfg, tv, user, kind, _int(body.get("tmdb_id"))))
            return

        # ---- admin only --------------------------------------------------
        self.require_admin()

        if path == "/api/watchlinks":
            FY.set_watch_link(_int(body.get("person_id")), body.get("plex_account_id"))
            try:
                aid = int(body.get("plex_account_id") or 0)
            except (TypeError, ValueError):
                aid = 0
            if aid > 0:
                # Fill "Rate these" for that person now instead of waiting for the next refresh.
                def _pull(a=aid):
                    try:
                        R.refresh_watch_account(cfg, a)
                    except Exception as e:
                        from .logutil import log_warning
                        log_warning("Couldn't read Plex watch history for a linked user (%s)." % type(e).__name__)
                threading.Thread(target=_pull, daemon=True).start()
            self.send_json({"ok": True, "people": FY.watch_links()})
            return

        if path.startswith("/api/settings/"):
            parts = path.split("/")
            if len(parts) == 5 and parts[3] == "test":
                kind = parts[4]
                for v in body.values():
                    if isinstance(v, str) and any(ord(c) < 32 for c in v):
                        self.send_json({"ok": False, "error": "That value has a line break or control character in it. Paste it again."})
                        return
                if kind == "plex":
                    res = S.test_plex(cfg, url=body.get("url"), token=str(body.get("token") or "") or None,
                                      connect_ip=body.get("connect_ip"))
                elif kind == "qbittorrent":
                    res = S.test_qbit(cfg, url=body.get("url"), username=body.get("username"),
                                      password=str(body.get("password") or "") or None)
                elif kind == "tmdb":
                    res = S.test_tmdb(cfg, str(body.get("value") or ""))
                elif kind == "jellyfin":
                    res = S.test_jellyfin(cfg, url=body.get("url"), api_key=str(body.get("api_key") or "") or None)
                elif kind == "downloads":
                    res = S.test_downloads(cfg, str(body.get("client") or ""), body)
                elif kind == "rss":
                    res = S.test_rss(cfg, str(body.get("feed_url") or "") or None)
                else:
                    raise ApiError("not_found", 404)
                self.send_json(res)
                return
            if len(parts) == 5 and parts[3] == "save":
                try:
                    res = S.save_section(cfg, parts[4], body)
                except ValueError as e:
                    res = {"ok": False, "error": str(e)}
                if res.pop("apply_localname", False):
                    from . import localname
                    cfg.reload_live()
                    localname.apply(cfg, Handler, _attach_for(self.server))
                if res.get("ok"):
                    res["settings"] = S.public(cfg)
                self.send_json(res)
                return
            if path == "/api/settings/restart":
                if not S.can_restart():
                    raise ApiError("bad_request", 400, "Restart it yourself: close the window and start it again.")
                if R.STATE.running or M.STATE.running:
                    raise ApiError("bad_request", 409, "A refresh is running. Restart when it finishes.")
                fresh = cfg.file_values()
                port = cfg.cli_overrides.get("port") or fresh.port
                self.send_json({"ok": True, "port": port, "host": cfg.cli_overrides.get("host") or fresh.host})
                S.restart_soon()
                return
            raise ApiError("not_found", 404)

        if path == "/api/movies/refresh":
            if not TM.configured(cfg):
                raise ApiError("bad_request", 400, "Add a TMDB read token to config.ini first (see the Movies tab).")
            started = M.start_refresh(cfg)
            self.send_json({"ok": True, "started": started, "state": M.STATE.snapshot()})
            return

        if path.startswith("/api/movies/requests/"):
            parts = path.split("/")
            if len(parts) != 6:
                raise ApiError("not_found", 404)
            req = M.decide(_int(parts[4]), parts[5], user)
            out = {"ok": True, "request": req, "pending": F.badge_count(cfg.auto_track_requests)}
            try:
                with db() as conn:   # a decision can track or untrack the movie: keep wanted.txt in step
                    R.write_exports(conn, cfg)
            except Exception as e:
                # The decision is saved either way; only the export files are behind.
                from .logutil import log_warning
                log_warning(f"Couldn't update the export files after a movie request decision ({type(e).__name__}).")
                out["warning"] = "Saved, but the wanted.txt export couldn’t be updated. It catches up on the next refresh."
            self.send_json(out)
            return

        if path.startswith("/api/movies/") and path.endswith("/pick"):
            parts = path.split("/")
            M.set_pick(_int(parts[3]), str(body.get("state") or ""), user.get("name", ""))
            with db() as conn:
                R.write_exports(conn, cfg)
            self.send_json({"ok": True})
            return

        if path == "/api/refresh":
            # Claim the lock here, so "started" is only said when this request really starts one.
            if R.STATE.running or not R.REFRESH_LOCK.acquire(blocking=False):
                self.send_json({"ok": True, "already": True, **R.STATE.snapshot()})
                return

            def job():
                try:
                    R.run_refresh(cfg, tv, full_status=bool(body.get("full")))
                except Exception:
                    traceback.print_exc()
                finally:
                    R.REFRESH_LOCK.release()

            try:
                threading.Thread(target=job, daemon=True).start()
            except BaseException:
                R.REFRESH_LOCK.release()
                raise
            self.send_json({"ok": True, "started": True})
            return

        if path.startswith("/api/shows/") and path.endswith("/track"):
            parts = path.split("/")
            show_id = _int(parts[3] if len(parts) > 3 else "")
            R.set_track(cfg, tv, show_id, bool(body.get("track")), user["id"])
            self.send_json({"ok": True})
            return

        if path == "/api/shows/add":
            tid = _int(body.get("tvmaze_id"))
            show_id = R.add_tvmaze_show(cfg, tv, tid, user["id"], track=bool(body.get("track", True)))
            self.send_json({"ok": True, "id": show_id})
            return

        if path == "/api/ignore/batch":
            items = body.get("items")
            if not isinstance(items, list):
                raise ApiError("bad_request", 400)
            self.send_json(R.add_ignores_batch(cfg, items, user["id"]))
            return

        if path == "/api/ignore/undo":
            self.send_json(R.undo_ignores_batch(cfg, str(body.get("undo") or "")))
            return

        if path == "/api/ignore":
            R.add_ignore(cfg, _int(body.get("show_id")), int(body.get("season") or 0),
                         int(body.get("episode") or 0), user["id"])
            self.send_json({"ok": True})
            return

        if path == "/api/dontcare":
            tid = body.get("tvmaze_id")
            sid = body.get("show_id")
            if not tid and not sid:
                raise ApiError("bad_request", 400)
            res = R.set_dontcare(
                cfg, tv,
                tvmaze_id=_int(tid) if tid else None,
                show_id=_int(sid) if sid else None,
                title=str(body.get("title") or ""),
                network=str(body.get("network") or ""),
                is_streaming=bool(body.get("is_streaming")),
            )
            self.send_json({"ok": True, **res})
            return

        if path == "/api/dontcare/remove":
            tid = body.get("tvmaze_id")
            sid = body.get("show_id")
            if not tid and not sid:
                raise ApiError("bad_request", 400)
            R.clear_dontcare(tvmaze_id=_int(tid) if tid else None, show_id=_int(sid) if sid else None)
            self.send_json({"ok": True})
            return

        if path == "/api/requests/seen":
            if cfg.family_mode:
                F.mark_seen()
            self.send_json({"ok": True, "pending": F.badge_count(cfg.auto_track_requests) if cfg.family_mode else 0})
            return

        if path.startswith("/api/requests/"):
            if not cfg.family_mode:
                raise ApiError("forbidden", 403)
            parts = path.split("/")
            if len(parts) != 5:
                raise ApiError("not_found", 404)
            req_id = _int(parts[3])
            action = parts[4]
            with db() as conn:
                cur = F._get_request(conn, req_id)
                cur_status, cur_auto = cur["status"], bool(cur["auto"])
            if action == "approve":
                req = F.approve_request(req_id, user["id"], cfg, tv)
            elif action == "untrack":
                req = F.untrack_request(req_id, user["id"], cfg, tv, status="untracked")
            elif action == "decline":
                if cur_status == "added":
                    req = F.untrack_request(req_id, user["id"], cfg, tv, status="declined")
                else:
                    req = F.decline_request(req_id, user["id"])
            elif action == "undo":
                if cur_auto and cur_status in ("untracked", "declined"):
                    req = F.readd_request(req_id, cfg, tv)
                else:
                    req = F.undo_request(req_id, cfg, tv)
            else:
                raise ApiError("not_found", 404)
            self.send_json({"ok": True, "request": req, "pending": F.badge_count(cfg.auto_track_requests)})
            return

        if path == "/api/people/add":
            if not cfg.family_mode:
                raise ApiError("forbidden", 403)
            person = F.add_person(body.get("name") or "", str(body.get("pin") or ""), body.get("role") or "member")
            self.send_json({"ok": True, "person": person, "people": F.list_people()})
            return

        if path.startswith("/api/people/"):
            if not cfg.family_mode:
                raise ApiError("forbidden", 403)
            parts = path.split("/")
            if len(parts) != 5:
                raise ApiError("not_found", 404)
            pid = _int(parts[3])
            action = parts[4]
            if action == "update":
                F.update_person(
                    pid,
                    name=body.get("name") if "name" in body else None,
                    pin=str(body.get("pin") or "") if "pin" in body else None,
                    role=body.get("role") if "role" in body else None,
                )
            elif action == "remove":
                F.remove_person(pid, user["id"])
            else:
                raise ApiError("not_found", 404)
            self.send_json({"ok": True, "people": F.list_people()})
            return

        raise ApiError("not_found", 404)



def _with_schedule(snap, cfg):
    snap = dict(snap or {})
    snap.update(autosched.schedule_fields(cfg))
    snap["rss_on"] = bool(getattr(cfg, "rss_feed_url", ""))
    return snap


def _attach_for(main):
    def attach(httpd):
        httpd.secret = main.secret  # type: ignore
        httpd.cfg = main.cfg  # type: ignore
        httpd.tv = main.tv  # type: ignore
    return attach


def serve(cfg, tv):
    try:
        secret = load_secret()
    except SecretKeyError as e:
        raise SystemExit(str(e)) from None
    # After "Restart app now" on Windows the old copy may still hold the port
    # for a moment, so the new copy keeps trying for a few seconds.
    tries = 40 if os.environ.pop("WANTED_RESTARTED", "") == "1" else 1
    while True:
        try:
            httpd = ThreadingHTTPServer((cfg.host, cfg.port), Handler)
            break
        except OSError as e:
            if getattr(e, "errno", None) not in (98, 48, 10048) and getattr(e, "winerror", None) != 10048:
                raise
            tries -= 1
            if tries > 0:
                time.sleep(0.25)
                continue
            sys.stderr.write(
                f"Port {cfg.port} is already in use. Another copy of Wanted is probably running.\n"
                f"Close the other copy first. To restart Wanted, {RESTART_HOW}.\n"
            )
            return 1
    httpd.daemon_threads = True
    httpd.secret = secret  # type: ignore
    httpd.cfg = cfg  # type: ignore
    httpd.tv = tv  # type: ignore
    cfg.running = {"host": cfg.host, "port": cfg.port, "family_mode": cfg.family_mode}
    autosched.start_scheduler(cfg, tv)
    from . import rssfeed
    rssfeed.start_poller(cfg)
    if getattr(cfg, "local_name", False):
        try:
            from . import localname
            st = localname.apply(cfg, Handler, _attach_for(httpd))
            if st.get("running"):
                print(f"  On your home network by name: {st['url']}", flush=True)
            elif st.get("needs_setup"):
                print("  wanted.local is on but needs avahi-utils: sudo apt install avahi-utils", flush=True)
        except Exception:
            traceback.print_exc()
    shown = "127.0.0.1" if cfg.host in ("0.0.0.0", "") else cfg.host
    print(f"Wanted {APP_VERSION} is running at http://{shown}:{cfg.port}/", flush=True)
    if runtime() == "docker":
        print("  (Inside Docker: open it at the port you published, e.g. http://<server-ip>:8787/)", flush=True)
    elif cfg.host in ("0.0.0.0", ""):
        try:
            from . import netinfo
            ad = netinfo.addresses(cfg.port)
            for l in ad["lan"]:
                print(f"  On your home network: {l['url']}", flush=True)
            if ad["tailscale"]["url"]:
                print(f"  Over Tailscale: {ad['tailscale']['url']}", flush=True)
        except Exception:
            pass
        if not cfg.family_mode:
            print("Warning: Wanted is shared on your network but Family sharing is off, so anyone who can reach it "
                  "has admin access. Turn on Family sharing under Settings → Sharing.", flush=True)
    if runtime() == "windows-app" and not os.environ.get("WANTED_NO_BROWSER"):
        # Double-clicking Wanted.exe should land on the page, not just a console window.
        import webbrowser
        threading.Timer(1.0, webbrowser.open, args=(f"http://{shown}:{cfg.port}/",)).start()
        print("Leave this window open while you use Wanted. Close it to stop.", flush=True)
    if cfg.family_mode:
        print("Family sharing is on: people on your home network sign in with their name and PIN.", flush=True)
    print("Press Ctrl+C to stop.", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.", flush=True)
        httpd.server_close()
    return 0
