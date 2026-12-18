"""Movie content ratings (G, PG, PG-13, R, NC-17, NR) from TMDB release dates.

Read-only and light: a rating is looked up once per movie (TMDB
/movie/{id}/release_dates, or a release-dates answer the app already cached for
the Movies tab) and kept in the movie_cert table. Unrated titles are re-checked
after a week (new releases often get rated late); rated ones after 90 days.
"""
from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

from .db import db

US_CERTS = ("G", "PG", "PG-13", "R", "NC-17")
NR = "NR"
# Filter choices on Discover -> TMDB params (always certification_country=US).
FILTERS = {
    "G": {"certification": "G"},
    "PG": {"certification": "PG"},
    "PG-13": {"certification": "PG-13"},
    "R": {"certification": "R"},
    "NC-17": {"certification": "NC-17"},
    # .gte=G keeps unrated (NR, order 0 on TMDB) out of the "up to" lists.
    "upto_pg": {"certification.gte": "G", "certification.lte": "PG"},
    "upto_pg13": {"certification.gte": "G", "certification.lte": "PG-13"},
}
# What each filter allows, judged on the rating Wanted shows (TMDB's filter matches any
# US release, so a PG re-release can let a PG-13 film through "Up to PG").
ALLOWED = {"G": {"G"}, "PG": {"PG"}, "PG-13": {"PG-13"}, "R": {"R"}, "NC-17": {"NC-17"},
           "upto_pg": {"G", "PG"}, "upto_pg13": {"G", "PG", "PG-13"}}
_UNRATED = {"NR", "UNRATED", "NOT RATED", "N/A", "UR"}
# Theatrical first, then premiere, digital, physical, TV.
_TYPE_ORDER = {3: 0, 2: 1, 1: 2, 4: 3, 5: 4, 6: 5}
FRESH_RATED = 90 * 86400
FRESH_NR = 7 * 86400


def normalize(cert, country: str = "US") -> str:
    """Clean one certification string. '' when there isn't a usable one."""
    c = str(cert or "").strip()
    if not c:
        return ""
    if c.upper() in _UNRATED:
        return NR
    if (country or "US").upper() == "US":
        u = c.upper().replace(" ", "")
        return u if u in US_CERTS else ""
    return c[:10]


def from_release_dates(results, country: str = "US") -> str:
    """Pick the rating for `country` (else the US one) from TMDB release_dates results; NR if none."""
    country = (country or "US").upper()[:2]
    by_c = {}
    for r in results or []:
        by_c.setdefault((r.get("iso_3166_1") or "").upper(), []).extend(r.get("release_dates") or [])
    for c in dict.fromkeys([country, "US"]):
        entries = sorted(by_c.get(c) or [], key=lambda x: _TYPE_ORDER.get(int(x.get("type") or 0), 9))
        found = [normalize(x.get("certification"), c) for x in entries]
        real = [f for f in found if f and f != NR]
        if real:
            return real[0]
    return NR


def from_detail(detail) -> Optional[list]:
    """release_dates results from a /movie/{id}?append_to_response=release_dates answer (or None)."""
    if not isinstance(detail, dict):
        return None
    rd = detail.get("release_dates")
    if isinstance(rd, dict) and isinstance(rd.get("results"), list):
        return rd["results"]
    if isinstance(detail.get("results"), list):     # a plain /release_dates answer
        return detail["results"]
    return None


def plex_label(content_rating) -> str:
    """Plex's contentRating for an owned movie: 'PG-13' stays, 'gb/15' -> '15', 'Not Rated' -> 'NR'."""
    c = str(content_rating or "").strip()
    if not c:
        return ""
    if "/" in c:
        c = c.split("/", 1)[1]
    n = normalize(c, "US")
    return n or c[:10]


def store(conn, tmdb_id: int, cert: str, country: str) -> None:
    conn.execute("INSERT OR REPLACE INTO movie_cert (tmdb_id, cert, country, checked_at) VALUES (?,?,?,?)",
                 (int(tmdb_id), cert or NR, (country or "US").upper()[:2], time.time()))


def known(conn, ids, country: str = "US", now: Optional[float] = None, any_age: bool = False) -> dict:
    """{tmdb_id: cert} for ids with a stored rating for this country (still fresh unless any_age)."""
    now = now or time.time()
    ids = [int(i) for i in ids if i]
    out = {}
    for i in range(0, len(ids), 400):
        chunk = ids[i:i + 400]
        q = f"SELECT * FROM movie_cert WHERE tmdb_id IN ({','.join('?' * len(chunk))})"
        for r in conn.execute(q, chunk):
            if (r["country"] or "US") != (country or "US").upper()[:2]:
                continue
            age = now - float(r["checked_at"] or 0)
            if any_age or age < (FRESH_NR if r["cert"] == NR else FRESH_RATED):
                out[int(r["tmdb_id"])] = r["cert"]
    return out


def lookup(api, ids, country: str = "US", max_new: int = 24) -> dict:
    """Ratings for these TMDB movie ids, fetching at most `max_new` that aren't stored yet."""
    country = (country or "US").upper()[:2]
    ids = [int(i) for i in dict.fromkeys(ids) if i]
    with db() as conn:
        have = known(conn, ids, country)
        stale_nr = {t for t, c in known(conn, ids, country, any_age=True).items() if c == NR}
    todo = [i for i in ids if i not in have][:max(0, int(max_new))]
    nr_hours = max(1, int(FRESH_NR // 3600))

    def one(tid):
        # Rechecking an old "NR": cached answers older than the NR window don't count.
        hours = nr_hours if tid in stale_nr else 720
        # Reuse the Movies tab's cached detail (it already has release_dates) before asking TMDB.
        try:
            cached = api.peek(f"moviefull-{tid}", hours)
        except Exception:
            cached = None
        res = from_detail(cached)
        if res is None:
            try:
                res = from_detail(api.get(f"/movie/{tid}/release_dates", None, f"reldates-{tid}", hours))
            except Exception:
                return tid, None
        return tid, from_release_dates(res or [], country)

    if todo:
        with ThreadPoolExecutor(max_workers=6) as ex:
            got = list(ex.map(one, todo))
        with db() as conn:
            for tid, cert in got:
                if cert:
                    store(conn, tid, cert, country)
                    have[tid] = cert
    return have


def allowed(filter_key: str, cert: str) -> bool:
    """Does a shown rating fit the Discover rating filter? Unknown ('') is kept."""
    ok = ALLOWED.get(filter_key)
    return True if (ok is None or not cert) else cert in ok


def labels(conn, ids, country: str = "US") -> dict:
    """{tmdb_id: rating} from what's already stored — no network.

    Owned films use Plex's own contentRating; others the movie_cert table (any age).
    """
    ids = [int(i) for i in dict.fromkeys(ids) if i]
    if not ids:
        return {}
    out = {}
    for i in range(0, len(ids), 400):
        chunk = ids[i:i + 400]
        q = f"SELECT tmdb_id, content_rating FROM movies_owned WHERE tmdb_id IN ({','.join('?' * len(chunk))})"
        for r in conn.execute(q, chunk):
            lab = plex_label(r["content_rating"])
            if lab and int(r["tmdb_id"]) not in out:
                out[int(r["tmdb_id"])] = lab
    stored = known(conn, [i for i in ids if i not in out], country, any_age=True)
    out.update(stored)
    return out


def fill(cfg, items, max_new: int = 24, api=None) -> list:
    """Set item["cert"] on movie dicts (kind 'movie' or no kind) from stored ratings, then a
    small batch of TMDB lookups for the rest when a TMDB key is set. Returns the items."""
    movies = [it for it in items if it.get("kind", "movie") == "movie" and it.get("tmdb_id")]
    if not movies:
        return items
    country = getattr(cfg, "tmdb_country", "US") if cfg is not None else "US"
    ids = [int(it["tmdb_id"]) for it in movies]
    with db() as conn:
        have = labels(conn, ids, country)          # any age: shown if a fresh lookup fails
        current = set(known(conn, ids, country))   # fresh enough to skip asking again
        for i in range(0, len(ids), 400):
            chunk = ids[i:i + 400]
            for r in conn.execute(f"SELECT tmdb_id, content_rating FROM movies_owned WHERE tmdb_id IN "
                                  f"({','.join('?' * len(chunk))})", chunk):
                if plex_label(r["content_rating"]):
                    current.add(int(r["tmdb_id"]))   # Plex's own rating always wins
    need = [i for i in dict.fromkeys(ids) if i not in current]
    if need and max_new > 0 and cfg is not None:
        try:
            from . import tmdb as T
            if T.configured(cfg):
                have.update(lookup(api or T.TMDB(cfg), need, country, max_new=max_new))
        except Exception:
            pass
    for it in movies:
        it["cert"] = have.get(int(it["tmdb_id"]), it.get("cert") or "")
    return items


def matches_filter(filter_key: str, cert: str) -> bool:
    """Movies-tab Rating filter (same choices as Discover). Unknown ratings don't match a filter."""
    ok = ALLOWED.get(filter_key)
    return True if ok is None else (cert in ok)
