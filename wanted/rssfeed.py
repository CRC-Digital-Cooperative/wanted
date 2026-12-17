"""Optional RSS feed check (read-only).

You paste the RSS address your tracker or indexer gives you. Wanted downloads
that feed every few minutes and remembers every release name it has seen, then
marks each missing episode:

* "In RSS"  – the feed has listed a release for it (single episode or a season pack)
* "Too new" – nothing in the feed for it yet

It only reads the feed. It never downloads a torrent, never sends anything to the
feed's site except the request for the feed itself, and never logs the feed
address (it usually holds a private key).
"""
from __future__ import annotations

import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime

from . import qbit
from .db import db, meta_get, meta_set
from .httputil import BlockedHost, build_opener, check_url
from .util import UA

MAX_BYTES = 5_000_000
KEEP_DAYS = 120
MIN_MINUTES, MAX_MINUTES, DEFAULT_MINUTES = 5, 1440, 15

_LOCK = threading.Lock()
_STARTED = False


def ensure_tables(conn) -> None:
    # Plain execute() (not executescript, which commits first): this runs in the
    # middle of a refresh and must not commit that refresh's half-done work.
    conn.execute(
        "CREATE TABLE IF NOT EXISTS rss_seen (title TEXT PRIMARY KEY, first_seen REAL NOT NULL)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS rss_hits (show_id INTEGER NOT NULL, season INTEGER NOT NULL, "
        "episode INTEGER NOT NULL, title TEXT, first_seen REAL, PRIMARY KEY (show_id, season, episode))"
    )


def enabled(cfg) -> bool:
    return bool(getattr(cfg, "rss_feed_url", ""))


def valid_url(url: str) -> bool:
    try:
        u = urllib.parse.urlparse(url or "")
    except ValueError:
        return False
    return u.scheme in ("http", "https") and bool(u.hostname)


# ---------------------------------------------------------------------------
# reading the feed
# ---------------------------------------------------------------------------
def parse_feed(raw: bytes) -> list:
    """[{title, pub}] from RSS 2.0 or Atom. Refuses DTDs/entities (no XML bombs)."""
    head = raw[:4096].lower()
    if b"<!doctype" in head or b"<!entity" in raw.lower():
        raise ValueError("The feed has a DOCTYPE or entity in it, which Wanted doesn’t read.")
    root = ET.fromstring(raw)
    if root.tag.rsplit("}", 1)[-1].lower() not in ("rss", "feed", "rdf"):
        raise ValueError("That address didn’t return an RSS feed.")
    out = []
    for el in root.iter():
        tag = el.tag.rsplit("}", 1)[-1].lower()
        if tag not in ("item", "entry"):
            continue
        title, pub = "", 0.0
        for ch in el:
            ct = ch.tag.rsplit("}", 1)[-1].lower()
            if ct == "title":
                title = (ch.text or "").strip()
            elif ct in ("pubdate", "published", "updated") and ch.text and not pub:
                pub = _when(ch.text)
        if title:
            out.append({"title": re.sub(r"\s+", " ", title)[:400], "pub": pub})
    return out


def _when(text: str) -> float:
    try:
        return parsedate_to_datetime(text.strip()).timestamp()
    except (TypeError, ValueError, IndexError):
        pass
    try:
        from datetime import datetime
        return datetime.fromisoformat(text.strip().replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def fetch(cfg, url: str | None = None, timeout: int = 30) -> list:
    url = url or getattr(cfg, "rss_feed_url", "")
    check_url(url, cfg)
    opener = build_opener(cfg)
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/rss+xml, application/xml, text/xml"})
    with opener.open(req, timeout=timeout) as resp:
        raw = resp.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError("The feed is bigger than 5 MB.")
    return parse_feed(raw)


def friendly_error(e: Exception) -> str:
    """Never include the URL (it holds the private key)."""
    if isinstance(e, BlockedHost):
        return "That address isn’t allowed. Save the feed in Settings first."
    if isinstance(e, urllib.error.HTTPError):
        if e.code in (401, 403):
            return f"The feed said no ({e.code}). Check that the address (and its key) is right."
        return f"The feed answered with an error ({e.code})."
    if isinstance(e, urllib.error.URLError):
        return "Couldn’t reach the feed. Check the address and your internet connection."
    if isinstance(e, ET.ParseError):
        return "That address didn’t return an RSS feed."
    if isinstance(e, ValueError):
        return str(e) or "That address didn’t return an RSS feed."
    return f"Couldn’t read the feed ({type(e).__name__})."


# ---------------------------------------------------------------------------
# remembering and matching
# ---------------------------------------------------------------------------
def store(conn, items: list, now: float | None = None) -> int:
    ensure_tables(conn)
    now = now or time.time()
    before = conn.execute("SELECT COUNT(*) c FROM rss_seen").fetchone()["c"]
    for it in items:
        first = it.get("pub") or now
        first = min(first, now)
        conn.execute("INSERT OR IGNORE INTO rss_seen (title, first_seen) VALUES (?, ?)", (it["title"], first))
    conn.execute("DELETE FROM rss_seen WHERE first_seen < ?", (now - KEEP_DAYS * 86400,))
    after = conn.execute("SELECT COUNT(*) c FROM rss_seen").fetchone()["c"]
    return max(0, after - before)


def rebuild_hits(conn) -> int:
    """Match every remembered release name to shows: (show, season, episode|0 pack|-1 complete)."""
    ensure_tables(conn)
    shows = [dict(r) for r in conn.execute("SELECT id, title, year, in_plex FROM shows")]
    seen = list(conn.execute("SELECT title, first_seen FROM rss_seen ORDER BY first_seen"))
    hits = {}
    for r in seen:  # shows are matched in place (title keys are built once, not per name)
        for key, name in qbit.match_to_shows([{"name": r["title"]}], shows, copy=False).items():
            if key not in hits:
                hits[key] = (name, r["first_seen"])
    conn.execute("DELETE FROM rss_hits")
    conn.executemany("INSERT INTO rss_hits (show_id, season, episode, title, first_seen) VALUES (?, ?, ?, ?, ?)",
                     [(k[0], k[1], k[2], v[0], v[1]) for k, v in hits.items()])
    return len(hits)


def lookup(conn) -> dict:
    """(show_id, season, episode) -> {title, first_seen}; empty when no feed has been read."""
    try:
        return {(r["show_id"], int(r["season"]), int(r["episode"])): {"title": r["title"] or "", "first_seen": float(r["first_seen"] or 0)}
                for r in conn.execute("SELECT * FROM rss_hits")}
    except Exception:
        return {}


def hit_for(hits: dict, show_id, season, episode):
    """The feed release covering this episode (exact, season pack, or complete pack)."""
    s, e = int(season), int(episode)
    for k in ((show_id, s, e), (show_id, s, 0), (show_id, -1, 0)):
        if k in hits:
            return hits[k]
    return None


# ---------------------------------------------------------------------------
# polling
# ---------------------------------------------------------------------------
def poll(cfg) -> dict:
    """Read the feed once, remember new names, re-match. Returns a status dict."""
    if not enabled(cfg):
        return status(cfg)
    with _LOCK:
        now = time.time()
        if not enabled(cfg):
            return status(cfg)
        try:
            items = fetch(cfg)
            err = ""
        except Exception as e:  # never log the exception text: it may hold the URL
            items, err = [], friendly_error(e)
        with db() as conn:
            ensure_tables(conn)
            if err:
                meta_set(conn, "rss_last_error", err)
            else:
                # The remembered names belong to one feed address. If they're from another one (a switch
                # whose cleanup didn't finish), start fresh before adding this feed's names.
                fid = _feed_id(cfg)
                owner = meta_get(conn, "rss_history_for", "") or ""
                if owner and owner != fid:
                    conn.execute("DELETE FROM rss_seen")
                    conn.execute("DELETE FROM rss_hits")
                meta_set(conn, "rss_history_for", fid)
                new = store(conn, items, now)
                rebuild_hits(conn)
                meta_set(conn, "rss_last_error", "")
                meta_set(conn, "rss_last_ok", str(now))
                meta_set(conn, "rss_last_items", str(len(items)))
                meta_set(conn, "rss_last_new", str(new))
            meta_set(conn, "rss_last_try", str(now))
    return status(cfg)


def status(cfg) -> dict:
    out = {"on": enabled(cfg), "minutes": int(getattr(cfg, "rss_minutes", DEFAULT_MINUTES) or DEFAULT_MINUTES)}
    try:
        with db() as conn:
            ensure_tables(conn)
            out.update({
                "last_ok": float(meta_get(conn, "rss_last_ok", "0") or 0),
                "last_try": float(meta_get(conn, "rss_last_try", "0") or 0),
                "error": meta_get(conn, "rss_last_error", "") or "",
                "items": int(meta_get(conn, "rss_last_items", "0") or 0),
                "remembered": conn.execute("SELECT COUNT(*) c FROM rss_seen").fetchone()["c"],
                "matched": conn.execute("SELECT COUNT(*) c FROM rss_hits").fetchone()["c"],
            })
    except Exception:
        pass
    return out


def _url_id(url: str) -> str:
    """A short fingerprint of a feed address (the address itself holds a private key)."""
    import hashlib
    return hashlib.sha256((url or "").encode()).hexdigest()[:16]


def _feed_id(cfg) -> str:
    return _url_id(getattr(cfg, "rss_feed_url", "") or "")


def replace_feed(save, old_url: str = "") -> None:
    """Switch to a different feed: save() writes the new address; only if that works is the
    old feed's history cleared. Both happen under the poll lock, so a poll of the old
    address can't land in between. The history is first labelled as the old feed's, so if
    the cleanup fails, the next poll of the new feed still knows to start fresh."""
    with _LOCK:
        with db() as conn:
            ensure_tables(conn)
            if not (meta_get(conn, "rss_history_for", "") or ""):
                meta_set(conn, "rss_history_for", _url_id(old_url) if old_url else "unknown")
        save()
        _forget()


def forget(cfg) -> None:
    with _LOCK:
        _forget()


def _forget() -> None:
    with db() as conn:
        ensure_tables(conn)
        conn.execute("DELETE FROM rss_seen")
        conn.execute("DELETE FROM rss_hits")
        for k in ("rss_last_ok", "rss_last_try", "rss_last_error", "rss_last_items", "rss_last_new", "rss_history_for"):
            meta_set(conn, k, "")


def start_poller(cfg) -> None:
    """Background loop: read the feed every N minutes while a feed is set."""
    global _STARTED
    if _STARTED:
        return
    _STARTED = True

    def loop():
        last = 0.0
        while True:
            try:
                if enabled(cfg):
                    mins = max(MIN_MINUTES, min(MAX_MINUTES, int(getattr(cfg, "rss_minutes", DEFAULT_MINUTES) or DEFAULT_MINUTES)))
                    if time.time() - last >= mins * 60:
                        last = time.time()
                        poll(cfg)
            except Exception:
                pass
            time.sleep(30)

    threading.Thread(target=loop, name="rss-feed", daemon=True).start()
