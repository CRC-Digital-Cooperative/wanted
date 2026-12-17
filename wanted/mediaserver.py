"""Media server abstraction: [media] backend = plex | jellyfin (plex when unset).

Each function returns the same shapes whichever server is configured. All calls are read-only.
"""
from __future__ import annotations

from typing import Optional


def backend(cfg) -> str:
    b = getattr(cfg, "media_backend", "plex") or "plex"
    return b if b in ("jellyfin", "none") else "plex"


def label(cfg) -> str:
    return {"jellyfin": "Jellyfin", "none": "No media server"}.get(backend(cfg), "Plex")


def dump_libraries(cfg, progress=lambda m, **k: None):
    if backend(cfg) == "none":
        return [], [], {}
    if backend(cfg) == "jellyfin":
        from . import jellyfin
        return jellyfin.dump_libraries(cfg, progress)
    from . import plex
    return plex.dump_libraries(cfg, progress)


def read_movies(cfg, progress=lambda m, **k: None) -> list:
    if backend(cfg) == "none":
        return []
    if backend(cfg) == "jellyfin":
        from . import jellyfin
        return jellyfin.read_movies(cfg, progress)
    from .movies import read_plex_movies
    return read_plex_movies(cfg, progress)


def poster_bytes(cfg, thumb: str) -> Optional[bytes]:
    if backend(cfg) == "none":
        return None
    if backend(cfg) == "jellyfin":
        from . import jellyfin
        return jellyfin.poster_bytes(cfg, thumb)
    from . import plex
    return plex.plex_bytes(cfg, thumb)


def list_accounts(cfg) -> list:
    if backend(cfg) == "none":
        return []
    if backend(cfg) == "jellyfin":
        from . import jellyfin
        return jellyfin.list_accounts(cfg)
    from . import plex
    return plex.list_accounts(cfg)


def watch_history(cfg, account_id: int) -> list:
    if backend(cfg) == "none":
        return []
    if backend(cfg) == "jellyfin":
        from . import jellyfin
        return jellyfin.watch_history(cfg, int(account_id))
    from . import plex
    return plex.watch_history(cfg, int(account_id))


def watch_history_detail(cfg, account_id: int) -> tuple:
    """(per-title rows, per-episode rows) for one linked account. Read-only."""
    if backend(cfg) == "none":
        return [], []
    if backend(cfg) == "jellyfin":
        from . import jellyfin
        return jellyfin.watch_history_detail(cfg, int(account_id))
    from . import plex
    return plex.watch_history_detail(cfg, int(account_id))
