"""SQLite schema and helpers. Data stays on this machine."""
from __future__ import annotations

import os
import secrets
import tempfile
import time as _time
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from .paths import HOME_DIR, RESOURCE_DIR

APP_DIR = RESOURCE_DIR
# WANTED_DATA_DIR lets tests and trial runs use a separate folder (never the real data/).
DATA_DIR = Path(os.environ["WANTED_DATA_DIR"]).resolve() if os.environ.get("WANTED_DATA_DIR") else HOME_DIR / "data"
CACHE_DIR = DATA_DIR / "cache" / "tvmaze"
POSTER_DIR = DATA_DIR / "posters"
DB_PATH = DATA_DIR / "wanted.db"
SECRET_PATH = DATA_DIR / "secret.key"
TEMPLATE = APP_DIR / "templates" / "index.html"


def db() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


SECRET_LEN = 32


class SecretKeyError(RuntimeError):
    pass


def _read_secret() -> bytes:
    """The saved key, only if it's complete. A short or empty file is never used to sign sessions."""
    data = SECRET_PATH.read_bytes()
    if len(data) != SECRET_LEN:
        raise SecretKeyError(
            f"{SECRET_PATH} is damaged ({len(data)} bytes). Stop Wanted, delete that file and start it again "
            "(everyone will need to sign in again).")
    return data


def _wait_for_secret(seconds: float = 10.0) -> bytes:
    """Another process is creating the key: wait for the finished file."""
    end = _time.monotonic() + seconds
    while _time.monotonic() < end:
        if SECRET_PATH.exists() and SECRET_PATH.stat().st_size == SECRET_LEN:
            return _read_secret()
        _time.sleep(0.05)
    raise SecretKeyError(f"Timed out waiting for {SECRET_PATH.name} to be created. Start Wanted again.")


def load_secret() -> bytes:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if SECRET_PATH.exists():
        try:
            if os.name != "nt" and SECRET_PATH.stat().st_mode & 0o077:
                os.chmod(SECRET_PATH, 0o600)
        except OSError as e:
            print(f"Warning: couldn’t make {SECRET_PATH.name} private ({type(e).__name__}).")
        return _read_secret()
    val = secrets.token_bytes(SECRET_LEN)
    # Write the whole key to a private temp file first, then link it into place in one step:
    # no window where others could read it, no half-written key, and never overwriting a key
    # another process already published.
    fd, tmp = tempfile.mkstemp(prefix=".secret-", dir=str(DATA_DIR))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(val)
            f.flush()
            os.fsync(f.fileno())
        try:
            os.link(tmp, str(SECRET_PATH))          # fails if another process got there first
            return val
        except FileExistsError:
            return _wait_for_secret()
        except OSError:
            pass                                     # this filesystem has no hard links
        # Fallback: whoever creates the lock file first publishes the key; everyone else waits for it.
        lock = SECRET_PATH.with_name(SECRET_PATH.name + ".lock")
        try:
            lfd = os.open(str(lock), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            try:
                return _wait_for_secret()
            except SecretKeyError:
                if SECRET_PATH.exists():
                    raise
                # Never take over someone else's lock (two copies doing that at once could each
                # publish a different key). Ask for the leftover lock to be removed instead.
                raise SecretKeyError(
                    f"{lock} was left behind by a copy of Wanted that stopped while creating its key. "
                    "Make sure Wanted isn't running, delete that file, and start Wanted again.") from None
        try:
            if SECRET_PATH.exists():
                return _wait_for_secret()
            os.replace(tmp, str(SECRET_PATH))        # only the lock holder ever gets here
            return val
        finally:
            os.close(lfd)
            try:
                os.unlink(str(lock))
            except OSError:
                pass
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def init_db(cfg) -> None:
    with db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL UNIQUE,
                pin_hash TEXT,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS shows (
                id INTEGER PRIMARY KEY,
                plex_rating_key TEXT,
                tvmaze_id INTEGER,
                imdb_id TEXT,
                tvdb_id TEXT,
                tmdb_id TEXT,
                title TEXT NOT NULL,
                year INTEGER,
                library TEXT,
                tvmaze_status TEXT,
                in_plex INTEGER NOT NULL DEFAULT 0,
                added_at INTEGER,
                last_episode_added_at INTEGER,
                thumb TEXT,
                leaf_count INTEGER,
                updated_at TEXT
            );
            CREATE TABLE IF NOT EXISTS picks (
                user_id INTEGER NOT NULL,
                show_id INTEGER NOT NULL,
                track INTEGER NOT NULL,
                requested_by TEXT,
                PRIMARY KEY (user_id, show_id)
            );
            CREATE TABLE IF NOT EXISTS ignores (
                id INTEGER PRIMARY KEY,
                user_id INTEGER,
                show_id INTEGER,
                title TEXT,
                season INTEGER NOT NULL,
                episode INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS wanted (
                show_id INTEGER NOT NULL,
                season INTEGER NOT NULL,
                episode INTEGER NOT NULL,
                name TEXT,
                airdate TEXT,
                downloaded INTEGER NOT NULL DEFAULT 0,
                torrent_name TEXT,
                PRIMARY KEY (show_id, season, episode)
            );
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT
            );
            CREATE TABLE IF NOT EXISTS owned (
                show_id INTEGER NOT NULL,
                season INTEGER,
                episode INTEGER,
                title TEXT,
                airdate TEXT
            );
            """
        )
        _ensure_columns(conn)
        if not getattr(cfg, "family_mode", False):
            row = conn.execute("SELECT id FROM users WHERE name = ?", ("Me",)).fetchone()
            if not row:
                conn.execute(
                    "INSERT INTO users (name, pin_hash, created_at, role) VALUES (?, ?, ?, ?)",
                    ("Me", None, datetime.now(timezone.utc).isoformat(), None),
                )
        household_uid(conn)
        existing = {
            (r["title"], r["season"], r["episode"])
            for r in conn.execute("SELECT title, season, episode FROM ignores")
        }
        # Seeded ignores are title + episode only. Never create a shows row
        # for them — that would leave a phantom "Not in Plex" library card.
        for title, sn, en in cfg.seed_ignores:
            if (title, sn, en) not in existing:
                conn.execute(
                    "INSERT INTO ignores (user_id, show_id, title, season, episode) VALUES (NULL, NULL, ?, ?, ?)",
                    (title, sn, en),
                )


def meta_get(conn: sqlite3.Connection, key: str, default=None):
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def meta_set(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, value))


def household_uid(conn=None) -> int:
    """Picks and Need to find are household-wide, not per family member.

    The id is pinned in meta the first time it is resolved, so removing or
    renaming people never orphans the household's Track choices.
    """
    def _get(c):
        val = meta_get(c, "household_uid", "")
        if val:
            try:
                return int(val)
            except ValueError:
                pass
        row = c.execute("SELECT id FROM users ORDER BY id LIMIT 1").fetchone()
        if not row:
            return 1
        uid = int(row["id"])
        meta_set(c, "household_uid", str(uid))
        return uid
    if conn is not None:
        return _get(conn)
    with db() as c:
        return _get(c)


def _add_cols(conn, table: str, cols) -> None:
    have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    for name, typ in cols:
        if name not in have:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {typ}")


def _ensure_1203(conn) -> None:
    """2026.12.03: runtimes, genres, per-episode watch history, planner, unfinished shows."""
    _add_cols(conn, "owned", (("duration", "INTEGER"), ("view_count", "INTEGER"), ("last_viewed_at", "INTEGER")))
    _add_cols(conn, "shows", (("genres", "TEXT"), ("runtime", "INTEGER")))
    if conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='movies_owned'").fetchone():
        _add_cols(conn, "movies_owned", (("duration", "INTEGER"), ("genres", "TEXT")))
    conn.executescript(
        """
        -- Episode-level views per linked account (read-only copy of Plex/Jellyfin history).
        CREATE TABLE IF NOT EXISTS watch_episodes (
            account_id INTEGER NOT NULL,
            show_rk TEXT NOT NULL,
            season INTEGER NOT NULL,
            episode INTEGER NOT NULL,
            viewed_at INTEGER NOT NULL,
            duration INTEGER,
            PRIMARY KEY (account_id, show_rk, season, episode)
        );
        -- Watch planner. Times are UTC epoch seconds; user_ids is a comma list of people.
        CREATE TABLE IF NOT EXISTS plan_series (
            id INTEGER PRIMARY KEY,
            show_id INTEGER NOT NULL,
            title TEXT,
            user_ids TEXT NOT NULL,
            rule TEXT NOT NULL,
            created_by INTEGER,
            created_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS plan_sessions (
            id INTEGER PRIMARY KEY,
            series_id INTEGER,
            kind TEXT NOT NULL,
            ref TEXT NOT NULL,
            title TEXT NOT NULL,
            detail TEXT,
            user_ids TEXT NOT NULL,
            start_ts INTEGER NOT NULL,
            minutes INTEGER NOT NULL,
            created_by INTEGER,
            created_at INTEGER NOT NULL,
            done INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_plan_start ON plan_sessions(start_ts);
        -- "Still watching?" answers per person: keep | snooze | dropped.
        CREATE TABLE IF NOT EXISTS unfinished_state (
            user_id INTEGER NOT NULL,
            show_id INTEGER NOT NULL,
            state TEXT NOT NULL,
            until INTEGER NOT NULL DEFAULT 0,
            updated_at INTEGER NOT NULL,
            PRIMARY KEY (user_id, show_id)
        );
        -- My shows: titles watched on streaming/cable, added by hand. Show ids elsewhere
        -- (planner, unfinished, bumps) use -id so they never clash with library shows.
        CREATE TABLE IF NOT EXISTS my_titles (
            id INTEGER PRIMARY KEY,
            kind TEXT NOT NULL,
            tmdb_id INTEGER,
            tvmaze_id INTEGER,
            title TEXT NOT NULL,
            year INTEGER,
            poster_path TEXT,
            genres TEXT,
            runtime INTEGER,
            network TEXT,
            added_by INTEGER,
            added_at INTEGER NOT NULL
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_my_tmdb ON my_titles(kind, tmdb_id) WHERE tmdb_id IS NOT NULL;
        CREATE UNIQUE INDEX IF NOT EXISTS idx_my_tvmaze ON my_titles(kind, tvmaze_id) WHERE tvmaze_id IS NOT NULL;
        CREATE TABLE IF NOT EXISTS my_episodes (
            my_id INTEGER NOT NULL,
            season INTEGER NOT NULL,
            episode INTEGER NOT NULL,
            title TEXT,
            airdate TEXT,
            airstamp INTEGER,
            minutes INTEGER,
            PRIMARY KEY (my_id, season, episode)
        );
        -- Episodes (or a movie: season 0, episode 0) a person marked watched by hand.
        CREATE TABLE IF NOT EXISTS my_watched (
            user_id INTEGER NOT NULL,
            my_id INTEGER NOT NULL,
            season INTEGER NOT NULL,
            episode INTEGER NOT NULL,
            at INTEGER NOT NULL,
            PRIMARY KEY (user_id, my_id, season, episode)
        );
        -- Show B started while show A was left unfinished: B bumped A.
        CREATE TABLE IF NOT EXISTS bumps (
            user_id INTEGER NOT NULL,
            winner_show INTEGER NOT NULL,
            loser_show INTEGER NOT NULL,
            at INTEGER NOT NULL,
            PRIMARY KEY (user_id, winner_show, loser_show)
        );
        -- "Not tonight": hide a pick for a few days, no rating penalty.
        CREATE TABLE IF NOT EXISTS wtw_snooze (
            user_id INTEGER NOT NULL,
            kind TEXT NOT NULL,
            ref TEXT NOT NULL,
            until INTEGER NOT NULL,
            PRIMARY KEY (user_id, kind, ref)
        );
        """
    )


def _ensure_columns(conn) -> None:
    cols = {r[1] for r in conn.execute("PRAGMA table_info(shows)")}
    for name, typ in (
        ("network", "TEXT"),
        ("next_season", "INTEGER"),
        ("next_episode", "INTEGER"),
        ("next_name", "TEXT"),
        ("next_airdate", "TEXT"),
        ("missing_count", "INTEGER"),
    ):
        if name not in cols:
            conn.execute(f"ALTER TABLE shows ADD COLUMN {name} {typ}")
    ucols = {r[1] for r in conn.execute("PRAGMA table_info(users)")}
    if "role" not in ucols:
        conn.execute("ALTER TABLE users ADD COLUMN role TEXT")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS requests (
            id INTEGER PRIMARY KEY,
            tvmaze_id INTEGER,
            show_id INTEGER,
            title TEXT NOT NULL,
            network TEXT,
            requested_by INTEGER NOT NULL,
            note TEXT,
            status TEXT NOT NULL,
            created_at TEXT NOT NULL,
            decided_by INTEGER,
            decided_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_requests_status ON requests(status);
        CREATE INDEX IF NOT EXISTS idx_requests_user ON requests(requested_by, tvmaze_id);
        CREATE TABLE IF NOT EXISTS dontcare (
            key TEXT PRIMARY KEY,
            tvmaze_id INTEGER,
            show_id INTEGER,
            title TEXT,
            network TEXT,
            is_streaming INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        );
        """
    )
    rcols = {r[1] for r in conn.execute("PRAGMA table_info(requests)")}
    if "prev_track" not in rcols:
        conn.execute("ALTER TABLE requests ADD COLUMN prev_track INTEGER")
    if "prev_dontcare" not in rcols:
        conn.execute("ALTER TABLE requests ADD COLUMN prev_dontcare TEXT")
    if "auto" not in rcols:
        conn.execute("ALTER TABLE requests ADD COLUMN auto INTEGER NOT NULL DEFAULT 0")
    if "seen" not in rcols:
        # Existing requests count as already seen by the admin.
        conn.execute("ALTER TABLE requests ADD COLUMN seen INTEGER NOT NULL DEFAULT 1")
    wcols = {r[1] for r in conn.execute("PRAGMA table_info(wanted)")}
    if "qstate" not in wcols:
        conn.execute("ALTER TABLE wanted ADD COLUMN qstate TEXT NOT NULL DEFAULT ''")
    if "qprogress" not in wcols:
        conn.execute("ALTER TABLE wanted ADD COLUMN qprogress REAL NOT NULL DEFAULT 0")
    for name in ("q_added", "q_completed", "q_activity"):
        if name not in wcols:
            conn.execute(f"ALTER TABLE wanted ADD COLUMN {name} INTEGER NOT NULL DEFAULT 0")
    for name, typ in (("viewed_leaf_count", "INTEGER"), ("last_viewed_at", "INTEGER")):
        if name not in cols:
            conn.execute(f"ALTER TABLE shows ADD COLUMN {name} {typ}")
    if "plex_account_id" not in ucols:
        conn.execute("ALTER TABLE users ADD COLUMN plex_account_id INTEGER")
    conn.executescript(
        """
        -- 2026.12.02: ratings read (never written back) from Plex / Jellyfin. A rating made in
        -- Wanted (ratings table) always wins over the imported one for that person.
        CREATE TABLE IF NOT EXISTS imported_ratings (
            user_id INTEGER NOT NULL,
            kind TEXT NOT NULL,
            ref TEXT NOT NULL,
            stars INTEGER NOT NULL,
            source TEXT NOT NULL,
            title TEXT,
            year INTEGER,
            tmdb_id INTEGER,
            imported_at REAL NOT NULL,
            PRIMARY KEY (user_id, kind, ref)
        );
        -- 2026.12.01: per-person star ratings (1-5) for shows and movies.
        -- kind = 'show' (ref = shows.id) or 'movie' (ref = TMDB id, or 'rk:<plex key>').
        CREATE TABLE IF NOT EXISTS ratings (
            user_id INTEGER NOT NULL,
            kind TEXT NOT NULL,
            ref TEXT NOT NULL,
            stars INTEGER NOT NULL,
            title TEXT,
            year INTEGER,
            tmdb_id INTEGER,
            rated_at REAL NOT NULL,
            PRIMARY KEY (user_id, kind, ref)
        );
        CREATE TABLE IF NOT EXISTS rate_skips (
            user_id INTEGER NOT NULL,
            kind TEXT NOT NULL,
            ref TEXT NOT NULL,
            PRIMARY KEY (user_id, kind, ref)
        );
        -- For You: "Don't care" per person (kind = 'tv' or 'movie', TMDB ids).
        CREATE TABLE IF NOT EXISTS foryou_hide (
            user_id INTEGER NOT NULL,
            kind TEXT NOT NULL,
            tmdb_id INTEGER NOT NULL,
            title TEXT,
            created_at REAL NOT NULL,
            PRIMARY KEY (user_id, kind, tmdb_id)
        );
        -- Movies tracked or requested from For You (not part of a collection).
        CREATE TABLE IF NOT EXISTS foryou_movies (
            tmdb_id INTEGER PRIMARY KEY,
            title TEXT NOT NULL,
            year INTEGER,
            release_date TEXT,
            added_by TEXT,
            added_at TEXT
        );
        -- Titles/posters seen in TMDB recommendation lists (for local poster serving).
        CREATE TABLE IF NOT EXISTS tmdb_meta (
            kind TEXT NOT NULL,
            tmdb_id INTEGER NOT NULL,
            title TEXT,
            year INTEGER,
            poster_path TEXT,
            release_date TEXT,
            genre_ids TEXT,
            PRIMARY KEY (kind, tmdb_id)
        );
        -- Plex watch history per linked Plex account (read-only copy, rebuilt on refresh).
        CREATE TABLE IF NOT EXISTS plex_watch (
            account_id INTEGER NOT NULL,
            kind TEXT NOT NULL,
            rating_key TEXT NOT NULL,
            title TEXT,
            viewed_at INTEGER NOT NULL,
            PRIMARY KEY (account_id, kind, rating_key)
        );
        -- Per season: aired vs owned for tracked shows (rebuilt on refresh).
        CREATE TABLE IF NOT EXISTS season_status (
            show_id INTEGER NOT NULL,
            season INTEGER NOT NULL,
            aired INTEGER NOT NULL,
            owned INTEGER NOT NULL,
            finished INTEGER NOT NULL DEFAULT 0,
            complete INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (show_id, season)
        );
        """
    )
    mcols = {r[1] for r in conn.execute("PRAGMA table_info(movies_owned)")} if conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='movies_owned'").fetchone() else None
    if mcols is not None:
        for name in ("view_count", "last_viewed_at"):
            if name not in mcols:
                conn.execute(f"ALTER TABLE movies_owned ADD COLUMN {name} INTEGER")
        if "content_rating" not in mcols:
            conn.execute("ALTER TABLE movies_owned ADD COLUMN content_rating TEXT")
    ocols = {r[1] for r in conn.execute("PRAGMA table_info(owned)")}
    if "added_at" not in ocols:
        conn.execute("ALTER TABLE owned ADD COLUMN added_at INTEGER")
    for name, typ in (("new_season_num", "INTEGER"), ("new_season_date", "TEXT")):
        if name not in cols:
            conn.execute(f"ALTER TABLE shows ADD COLUMN {name} {typ}")
    have_first = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='wanted_first'"
    ).fetchone()
    conn.executescript(
        """
        -- When each Need to find item first appeared (epoch seconds). Survives
        -- refreshes, which rebuild the wanted table from scratch.
        CREATE TABLE IF NOT EXISTS wanted_first (
            show_id INTEGER NOT NULL,
            season INTEGER NOT NULL,
            episode INTEGER NOT NULL,
            first_seen REAL NOT NULL,
            PRIMARY KEY (show_id, season, episode)
        );
        -- Per person: previous visit, latest visit, and "Mark all seen" time.
        CREATE TABLE IF NOT EXISTS user_visits (
            user_id INTEGER PRIMARY KEY,
            prev_visit REAL NOT NULL DEFAULT 0,
            last_visit REAL NOT NULL DEFAULT 0,
            marked_seen REAL NOT NULL DEFAULT 0
        );
        -- Episodes of tracked shows airing soon (rebuilt on refresh).
        CREATE TABLE IF NOT EXISTS upcoming (
            show_id INTEGER NOT NULL,
            season INTEGER NOT NULL,
            episode INTEGER NOT NULL,
            name TEXT,
            airdate TEXT,
            airtime TEXT,
            airstamp TEXT,
            PRIMARY KEY (show_id, season, episode)
        );
        -- Season facts from TVmaze for tracked shows (finale = last episode).
        CREATE TABLE IF NOT EXISTS show_seasons (
            show_id INTEGER NOT NULL,
            season INTEGER NOT NULL,
            episode_order INTEGER,
            finale_ep INTEGER,
            premiere_date TEXT,
            PRIMARY KEY (show_id, season)
        );
        -- Movies (optional, needs a TMDB key).
        CREATE TABLE IF NOT EXISTS movies_owned (
            rating_key TEXT PRIMARY KEY,
            title TEXT,
            year INTEGER,
            tmdb_id INTEGER,
            imdb_id TEXT,
            library TEXT,
            added_at INTEGER,
            thumb TEXT,
            view_count INTEGER,
            last_viewed_at INTEGER,
            content_rating TEXT
        );
        -- Movie content ratings (G, PG, PG-13, R, NC-17, NR) from TMDB release dates.
        CREATE TABLE IF NOT EXISTS movie_cert (
            tmdb_id INTEGER PRIMARY KEY,
            cert TEXT NOT NULL,
            country TEXT NOT NULL DEFAULT 'US',
            checked_at REAL NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_movies_owned_tmdb ON movies_owned(tmdb_id);
        CREATE TABLE IF NOT EXISTS movie_collections (
            id INTEGER PRIMARY KEY,
            name TEXT,
            poster_path TEXT,
            updated_at TEXT
        );
        CREATE TABLE IF NOT EXISTS movie_parts (
            collection_id INTEGER NOT NULL,
            tmdb_id INTEGER NOT NULL,
            title TEXT,
            year INTEGER,
            release_date TEXT,
            status TEXT,
            release_type TEXT,
            released INTEGER NOT NULL DEFAULT 0,
            owned INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (collection_id, tmdb_id)
        );
        CREATE TABLE IF NOT EXISTS movie_picks (
            tmdb_id INTEGER PRIMARY KEY,
            state TEXT NOT NULL,
            title TEXT,
            year INTEGER,
            changed_by TEXT,
            changed_at TEXT
        );
        CREATE TABLE IF NOT EXISTS movie_requests (
            id INTEGER PRIMARY KEY,
            tmdb_id INTEGER NOT NULL,
            title TEXT NOT NULL,
            year INTEGER,
            collection TEXT,
            requested_by INTEGER NOT NULL,
            note TEXT,
            status TEXT NOT NULL,
            auto INTEGER NOT NULL DEFAULT 0,
            seen INTEGER NOT NULL DEFAULT 0,
            prev_state TEXT,
            created_at TEXT NOT NULL,
            decided_by INTEGER,
            decided_at TEXT
        );
        """
    )
    # The table is created by executescript (which commits on its own), so the backfill is
    # tracked by a flag that commits together with it: a stop in between just reruns it.
    if not have_first or not meta_get(conn, "wanted_first_backfilled"):
        # Upgrading: everything already on the list counts as seen.
        conn.execute(
            "INSERT OR IGNORE INTO wanted_first (show_id, season, episode, first_seen) "
            "SELECT show_id, season, episode, 0 FROM wanted"
        )
        meta_set(conn, "wanted_first_backfilled", "1")
    _ensure_1203(conn)
