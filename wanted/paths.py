"""Where Wanted keeps its files, and how to restart it, for each way it can run.

Ways it runs:
  * from the source zip with Python (start.sh / start.bat / systemd service)
  * as the Windows app (Wanted.exe, built with PyInstaller)
  * in Docker (the official image sets WANTED_HOME=/config)

Read-only files (the page template, config.example.ini) ship with the app.
Writable files (config.ini and data/) live in the "home" folder:
  * WANTED_HOME, when set (Docker uses /config)
  * the folder that holds Wanted.exe, for the Windows app
  * the app folder itself, when run from source (unchanged from before)
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

SOURCE_DIR = Path(__file__).resolve().parent.parent
FROZEN = bool(getattr(sys, "frozen", False))

# Bundled, read-only files. PyInstaller unpacks them to sys._MEIPASS.
RESOURCE_DIR = Path(getattr(sys, "_MEIPASS", SOURCE_DIR)) if FROZEN else SOURCE_DIR

if os.environ.get("WANTED_HOME"):
    HOME_DIR = Path(os.environ["WANTED_HOME"]).expanduser().resolve()
elif FROZEN:
    HOME_DIR = Path(sys.executable).resolve().parent
else:
    HOME_DIR = SOURCE_DIR

CONFIG_PATH = HOME_DIR / "config.ini"


def in_docker() -> bool:
    return os.environ.get("WANTED_DOCKER") == "1" or Path("/.dockerenv").exists()


def runtime() -> str:
    """One of: docker, windows-app, systemd, manual."""
    if in_docker():
        return "docker"
    if FROZEN and os.name == "nt":
        return "windows-app"
    if os.environ.get("INVOCATION_ID"):
        return "systemd"
    return "manual"


def restart_how() -> str:
    """How to restart the app by hand, as a phrase that follows "To restart, ..."."""
    rt = runtime()
    if rt == "docker":
        return "restart the container (for example: docker restart wanted)"
    if rt == "windows-app":
        return "close the Wanted window and open Wanted.exe again"
    if rt == "systemd" or (os.name == "posix" and not FROZEN and _has_user_service()):
        return "run systemctl --user restart plex-wanted"
    if os.name == "nt":
        return "close the Wanted window and start it again"
    return "stop it with Ctrl+C and start it again"


def _has_user_service() -> bool:
    base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return (base / "systemd" / "user" / "plex-wanted.service").exists()


RESTART_HOW = restart_how()
