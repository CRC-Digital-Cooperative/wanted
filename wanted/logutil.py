"""Stderr logging for the systemd journal. Never includes tokens or passwords."""
from __future__ import annotations

import logging
import sys

from .health import sanitize_error

LOGGER = logging.getLogger("plexwanted")


def setup_logging() -> None:
    if LOGGER.handlers:
        return
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    LOGGER.addHandler(handler)
    LOGGER.setLevel(logging.INFO)
    LOGGER.propagate = False


def safe_error(exc, cfg=None) -> str:
    try:
        return sanitize_error(exc, cfg)
    except Exception:
        return type(exc).__name__


def log_warning(msg: str, *args) -> None:
    LOGGER.warning(msg, *args)


def log_info(msg: str, *args) -> None:
    LOGGER.info(msg, *args)


def log_exception(msg: str, exc, cfg=None) -> None:
    LOGGER.warning("%s: %s", msg, safe_error(exc, cfg))
