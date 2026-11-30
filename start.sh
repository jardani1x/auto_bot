#!/usr/bin/env bash
# autobot one-click launcher for macOS and Linux.
#
#   ./start.sh               live Base prices (paper trading)
#   ./start.sh --simulate    offline demo prices
#
# 1. Finds Python 3.10+; if missing, offers to install it with brew / apt / dnf / pacman (asks first).
# 2. Creates .venv if missing.
# 3. Installs the libraries into .venv if any are missing or pyproject.toml changed.
# 4. Starts the dashboard in the background, opens it in the browser, then runs the bot here.
#    Ctrl+C stops both.
#
# Optional environment variables:
#   AUTOBOT_NONINTERACTIVE=1  never ask questions (answers "no" to installing Python)
#   AUTOBOT_NO_DASHBOARD=1    only run the bot
#   AUTOBOT_NO_BROWSER=1      do not open the browser
#
# Paper trading only: nothing here can sign or send a transaction.

set -euo pipefail
cd "$(dirname "$0")"

NONINTERACTIVE="${AUTOBOT_NONINTERACTIVE:-0}"
VENV_PY=".venv/bin/python"

say() { printf '%s\n' "$*"; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

ask() {  # ask "question" -> returns 0 for yes
    if [ "$NONINTERACTIVE" = "1" ] || [ ! -t 0 ]; then
        return 1
    fi
    local answer
    read -r -p "$1 [y/N] " answer
    [[ "$answer" =~ ^[Yy] ]]
}

PY=""
find_python() {
    local c
    for c in python3.13 python3.12 python3.11 python3.10 python3 python; do
        if command -v "$c" >/dev/null 2>&1 &&
            "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' >/dev/null 2>&1; then
            PY="$(command -v "$c")"
            return 0
        fi
    done
    return 1
}

install_python() {
    case "$(uname -s)" in
    Darwin)
        if command -v brew >/dev/null 2>&1; then
            ask "Python 3.10+ not found. Install Python 3.12 with Homebrew now?" && brew install python@3.12 && return 0
        else
            say "Install Python from https://www.python.org/downloads/macos/ (or install Homebrew from https://brew.sh), then run ./start.sh again."
        fi
        ;;
    Linux)
        if command -v apt-get >/dev/null 2>&1; then
            ask "Python 3.10+ not found. Install python3, python3-venv and python3-pip with apt? (uses sudo, will ask for your password)" &&
                sudo apt-get update && sudo apt-get install -y python3 python3-venv python3-pip && return 0
        elif command -v dnf >/dev/null 2>&1; then
            ask "Python 3.10+ not found. Install python3 and python3-pip with dnf? (uses sudo)" &&
                sudo dnf install -y python3 python3-pip && return 0
        elif command -v pacman >/dev/null 2>&1; then
            ask "Python 3.10+ not found. Install python and python-pip with pacman? (uses sudo)" &&
                sudo pacman -S --needed --noconfirm python python-pip && return 0
        elif command -v zypper >/dev/null 2>&1; then
            ask "Python 3.10+ not found. Install python3 with zypper? (uses sudo)" &&
                sudo zypper install -y python3 python3-pip && return 0
        else
            say "No supported package manager found. Install Python 3.10+ from https://www.python.org/downloads/ and run ./start.sh again."
        fi
        ;;
    *)
        say "Unsupported system $(uname -s). On Windows, use start.bat."
        ;;
    esac
    return 1
}

say "=== autobot launcher (paper trading only, never signs transactions) ==="

# 1. Python
if ! find_python; then
    install_python || die "Python 3.10 or newer is required and was not installed."
    find_python || die "Python was installed but is not on PATH yet. Open a new terminal and run ./start.sh again."
fi
say "Python: $PY ($("$PY" -c 'import platform; print(platform.python_version())'))"

# 2. Virtual environment
if [ ! -x "$VENV_PY" ]; then
    say "Creating virtual environment in .venv ..."
    if ! "$PY" -m venv .venv; then
        # Debian/Ubuntu ship venv separately.
        ver="$("$PY" -c 'import sys; print(f"{sys.version_info[0]}.{sys.version_info[1]}")')"
        if command -v apt-get >/dev/null 2>&1 &&
            ask "Creating .venv failed; Debian/Ubuntu needs the python${ver}-venv package. Install it with apt? (uses sudo)"; then
            sudo apt-get install -y "python${ver}-venv"
            "$PY" -m venv --clear .venv || die "Could not create .venv."
        else
            die "Could not create .venv. On Debian/Ubuntu run: sudo apt-get install python${ver}-venv"
        fi
    fi
fi

# 3. Libraries
if "$VENV_PY" scripts/deps_ok.py; then
    say "Libraries already installed."
else
    say "Installing libraries into .venv (first run takes a minute) ..."
    "$VENV_PY" -m pip install --upgrade pip
    "$VENV_PY" -m pip install -e .
    "$VENV_PY" scripts/deps_ok.py --write
    "$VENV_PY" scripts/deps_ok.py || die "Libraries still missing after install; see the messages above."
    say "Libraries installed."
fi

# 4. Run
DASH_PID=""
cleanup() {
    if [ -n "$DASH_PID" ]; then
        kill "$DASH_PID" 2>/dev/null || true
        wait "$DASH_PID" 2>/dev/null || true
    fi
}
trap cleanup EXIT

if [ "${AUTOBOT_NO_DASHBOARD:-0}" != "1" ]; then
    .venv/bin/autobot dashboard &
    DASH_PID=$!
    if [ "${AUTOBOT_NO_BROWSER:-0}" != "1" ]; then
        (
            sleep 3
            if command -v open >/dev/null 2>&1 && [ "$(uname -s)" = "Darwin" ]; then
                open http://127.0.0.1:8000
            elif command -v xdg-open >/dev/null 2>&1; then
                xdg-open http://127.0.0.1:8000 >/dev/null 2>&1
            fi
        ) &
    fi
fi

say "Starting the bot. Press Ctrl+C to stop."
.venv/bin/autobot run "$@"
