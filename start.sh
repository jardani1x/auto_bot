#!/usr/bin/env sh
# One-click start for Mac, Linux and Raspberry Pi.
#   ./start.sh          start the bot + dashboard
#   ./start.sh setup    answer a few questions to change settings / add a key
#   ./start.sh check    test settings, price feed and key without trading
# Nothing needs to be installed except Python 3.9 or newer.

cd "$(dirname "$0")" || exit 1

# Find a Python that is new enough.
PY=""
for candidate in python3 python; do
    if command -v "$candidate" >/dev/null 2>&1 &&
       "$candidate" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' 2>/dev/null; then
        PY="$candidate"
        break
    fi
done
if [ -z "$PY" ]; then
    echo "Python 3.9 or newer is needed."
    echo "  Raspberry Pi / Debian / Ubuntu:  sudo apt install python3"
    echo "  Mac:                             https://www.python.org/downloads/"
    exit 1
fi

# First time: offer setup (only when someone is at the keyboard).
if [ "$#" -eq 0 ] && [ ! -f .env ] && [ -t 0 ]; then
    echo "First run: let's set things up (press Enter to accept the safe defaults)."
    "$PY" -m autobot setup || exit 1
fi

# No screen attached (e.g. Pi over SSH)? Don't try to open a browser.
EXTRA=""
if [ "$#" -eq 0 ] && [ -z "$DISPLAY" ] && [ "$(uname)" != "Darwin" ]; then
    EXTRA="--no-browser"
fi

if [ "$#" -eq 0 ]; then
    exec "$PY" -m autobot run $EXTRA
else
    exec "$PY" -m autobot "$@"
fi
