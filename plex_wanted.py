#!/usr/bin/env python3
"""Wanted — local, private, read-only missing-episode dashboard.

Standard library only (Python 3.9+). Talks only to the configured media
server (Plex or Jellyfin), the configured download client, api.tvmaze.com,
and TMDB when a key is set (see PRIVACY.md). Never logs tokens or passwords.
Never adds, deletes, pauses, or searches for downloads.
"""
from __future__ import annotations

import argparse
import configparser
import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from wanted.paths import CONFIG_PATH
from wanted.config import Config
from wanted.db import DATA_DIR, CACHE_DIR, db, init_db, meta_get
from wanted.logutil import setup_logging
from wanted.refresh import STATE, bootstrap, run_refresh, wanted_payload
from wanted.server import serve
from wanted.tvmaze import TVmaze


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="Wanted — local missing-episode dashboard (read-only).")
    p.add_argument("--config", default=str(CONFIG_PATH), help="Path to config.ini")
    p.add_argument("--refresh", action="store_true", help="Run a refresh and exit (no web UI).")
    p.add_argument("--serve", action="store_true", help="Start the web UI after a refresh.")
    p.add_argument("--no-qbit", action="store_true", help="Skip qBittorrent even if enabled in config.")
    p.add_argument("--days", type=int, help="Override the recently-added window, in days.")
    p.add_argument("--years", type=int, help="Override the aired-episode lookback, in years.")
    p.add_argument("--all-shows", action="store_true", help="Also look up TVmaze status for the whole library (slower).")
    p.add_argument("--show", dest="show_filter", help="Only print this show title after refresh.")
    p.add_argument("--host", help="Override bind host.")
    p.add_argument("--port", type=int, help="Override bind port.")
    return p.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    from wanted.httputil import RedactingStream, register_config
    import os
    # A copy started without a console (e.g. relaunched by "Restart app now" on
    # Windows) can have no stdout/stderr; write to nowhere instead of crashing.
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")  # e.g. a Windows console that can't show "→"
        except Exception:
            pass
    holder = {}
    secrets_fn = lambda: holder["cfg"].secret_values() if "cfg" in holder else []
    sys.stdout = RedactingStream(sys.stdout, secrets_fn)
    sys.stderr = RedactingStream(sys.stderr, secrets_fn)
    setup_logging()
    cfg_path = Path(args.config)
    if not cfg_path.exists():
        # First run: start anyway. The page opens Settings so nothing needs
        # hand editing; saving there creates config.ini (mode 600).
        sys.stderr.write(
            f"No config file yet at {cfg_path}. Open the app and finish setup under Settings.\n"
        )
    try:
        cfg = Config(cfg_path)
    except configparser.Error as e:
        # Don't print the parser's message: it quotes the bad line, which could be a pasted secret.
        where = f" near line {e.lineno}" if getattr(e, "lineno", None) else ""
        sys.stderr.write(f"{cfg_path} couldn't be read{where}. Fix that line (or restore "
                         f"{cfg_path.name}.bak) and start Wanted again.\n")
        return 2
    holder["cfg"] = cfg
    register_config(cfg)
    if args.no_qbit:
        cfg.no_qbit = True
        cfg.qbit_enabled = False
        cfg.cli_overrides["no_qbit"] = True
    if args.days is not None:
        cfg.days = args.days
    if args.years is not None:
        cfg.years = args.years
    if args.host:
        cfg.host = args.host
        cfg.cli_overrides["host"] = args.host
    if args.port:
        cfg.port = args.port
        cfg.cli_overrides["port"] = args.port
    cfg.apply_sign_in_rule()
    init_db(cfg)
    tv = TVmaze(cfg)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    CACHE_DIR.mkdir(parents=True, exist_ok=True)

    with db() as conn:
        last = meta_get(conn, "last_refresh", "")
        if last:
            STATE.set(last_refresh=last)

    if (args.refresh or args.show_filter) and not cfg.media_ready():
        sys.stderr.write(f"{cfg.media_label()} isn't set up yet. Start the app and finish it under Settings.\n")
        return 2
    if args.refresh or args.show_filter:
        counts = run_refresh(cfg, tv, full_status=args.all_shows)
        with db() as conn:
            wanted = wanted_payload(conn)
        if args.show_filter:
            q = args.show_filter.lower()
            wanted = [s for s in wanted if q in s["title"].lower()]
        print(
            f"Refresh complete. Shows in library: {counts.get('shows', 0)}. "
            f"Tracked: {counts.get('tracked', 0)}. "
            f"Wanted: {counts.get('wanted_shows', 0)} shows, "
            f"{counts.get('wanted_episodes', 0)} episodes"
            + (f", {counts.get('downloaded', 0)} already downloaded." if counts.get("downloaded") else "."),
            flush=True,
        )
        under = [s for s in wanted if len(s["missing"]) < 5]
        rest = [s for s in wanted if len(s["missing"]) >= 5]
        if under:
            print("\n-- Fewer than 5 missing --", flush=True)
            for s in under:
                print(f"{s['title']}: {s['range']}", flush=True)
        if rest:
            print("\n-- 5 or more missing --", flush=True)
            for s in rest:
                print(f"{s['title']}: {s['range']}", flush=True)
        if not wanted:
            if args.show_filter:
                print(f"No tracked shows matching “{args.show_filter}” have missing episodes.", flush=True)
            else:
                print("No missing episodes for tracked shows.", flush=True)
        print(f"\nWrote {DATA_DIR / 'wanted.txt'} and {DATA_DIR / 'wanted.csv'}", flush=True)
        if args.refresh and not args.serve:
            return 0

    return serve(cfg, tv) or 0


if __name__ == "__main__":
    sys.exit(main())
