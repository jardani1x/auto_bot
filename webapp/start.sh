#!/usr/bin/env sh
# start.sh - start the Pocket Swap web app on macOS / Linux / Raspberry Pi.
# Usage: ./start.sh            (then open the address it prints)
cd "$(dirname "$0")" || exit 1
if command -v python3 >/dev/null 2>&1; then PY=python3
elif command -v python >/dev/null 2>&1; then PY=python
else echo "Python 3 is needed: https://www.python.org/downloads/"; exit 1
fi
exec "$PY" serve.py
