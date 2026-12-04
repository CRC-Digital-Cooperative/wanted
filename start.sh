#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$(readlink -f "$0" 2>/dev/null || echo "$0")")"

if ! command -v python3 >/dev/null 2>&1; then
    echo "Python 3 was not found. Install Python 3.9 or newer, for example:"
    echo "  sudo apt install python3"
    exit 1
fi

if [ ! -f config.ini ]; then
    echo "First time? Open the address below and finish setup under Settings."
    echo "(No need to edit config.ini by hand; the app writes it for you.)"
    echo
fi

echo "Starting Wanted at http://127.0.0.1:8787/"
echo "Leave this terminal open. Press Ctrl+C to stop."
echo
exec python3 plex_wanted.py "$@"
