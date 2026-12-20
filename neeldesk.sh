#!/usr/bin/env bash
# =============================================================================
# NEELDESK — Linux / POSIX launcher for the Python CLI
# =============================================================================
#
# This is a thin wrapper. All real logic lives in `src/neeldesk/cli.py`, so the
# Linux and Windows entry points can never drift apart.
#
# Usage
# -----
#   ./neeldesk.sh setup              # idempotent installation (3 steps)
#   ./neeldesk.sh start              # foreground: data, engine, API, dashboard
#   ./neeldesk.sh stop               # authenticated local stop (no signals)
#   ./neeldesk.sh status             # environment / database / lock snapshot
#   ./neeldesk.sh --help             # full command list
#
#   ./neeldesk.sh test -- -k cli     # extra args after `--` go to pytest
#
# Installation
# ------------
#   chmod +x neeldesk.sh
#   ./neeldesk.sh setup
#   sudo ./neeldesk.sh install-service   # optional systemd unit
#
# Interpreter resolution order
# ----------------------------
#   1. $NEELDESK_PYTHON                       (explicit override)
#   2. <repo>/.venv/bin/python                (created by `setup`)
#   3. python3 on PATH
#   4. python on PATH
#
# Exit codes are passed straight through from the CLI.
# =============================================================================

set -euo pipefail

# --- Resolve the script directory portably (handles symlinks and spaces) -----
# `readlink -f` is GNU-only, so fall back where it is unavailable.
SCRIPT_PATH="${BASH_SOURCE[0]}"
while [ -L "$SCRIPT_PATH" ]; do
    LINK_DIR="$(cd -P -- "$(dirname -- "$SCRIPT_PATH")" >/dev/null 2>&1 && pwd)"
    SCRIPT_PATH="$(readlink -- "$SCRIPT_PATH")"
    case "$SCRIPT_PATH" in
        /*) ;;
        *) SCRIPT_PATH="$LINK_DIR/$SCRIPT_PATH" ;;
    esac
done
SCRIPT_DIR="$(cd -P -- "$(dirname -- "$SCRIPT_PATH")" >/dev/null 2>&1 && pwd)"

PYTHONPATH_DIR="$SCRIPT_DIR/src"

usage() {
    cat <<'USAGE'
NEELDESK — autonomous Binance USD-M futures trading desk

Usage:
  ./neeldesk.sh <command> [options]

Commands:
  setup              Idempotent 3-step installation (check / install / database)
  start              Run in the foreground (data, engine, API, dashboard)
  stop               Request a graceful stop through the local control endpoint
  restart            Stop, then start
  status             Show environment, database, lock and health status
  preflight          Read-only safety checks (never places an order)
  migrate            Run idempotent database migrations and seed rows
  backup             Create an encrypted backup of the database
  restore [file]     Decrypt, restore and verify a backup
  install-service    Install the systemd unit (Linux) or Task Scheduler task (Windows)
  kill               Trigger the kill switch (--scope LIVE|ALL)
  test               Run pytest (and Vitest when frontend/ exists)

Global options:
  --help, -h         Show this help (or `.<command> --help` for one command)
  --json             Machine-readable JSON output
  --verbose, -v      Extra diagnostic output
  --dry-run          Show what would be done without changing anything
  --database-url URL Override DATABASE_URL for a single command
  --version          Print the version and exit

Examples:
  ./neeldesk.sh setup check
  DATABASE_URL=sqlite+aiosqlite:///./neeldesk.db ./neeldesk.sh migrate
  ./neeldesk.sh status --json | python3 -m json.tool
  ./neeldesk.sh test -- -k test_cli
USAGE
}

# --- Interpreter discovery ---------------------------------------------------
find_python() {
    if [ -n "${NEELDESK_PYTHON:-}" ]; then
        if [ -x "$NEELDESK_PYTHON" ]; then
            printf '%s\n' "$NEELDESK_PYTHON"
            return 0
        fi
        printf 'neeldesk.sh: NEELDESK_PYTHON=%s is not executable\n' "$NEELDESK_PYTHON" >&2
        return 1
    fi
    if [ -x "$SCRIPT_DIR/.venv/bin/python" ]; then
        printf '%s\n' "$SCRIPT_DIR/.venv/bin/python"
        return 0
    fi
    if command -v python3 >/dev/null 2>&1; then
        command -v python3
        return 0
    fi
    if command -v python >/dev/null 2>&1; then
        command -v python
        return 0
    fi
    return 1
}

# --- No arguments: usage -----------------------------------------------------
if [ "$#" -eq 0 ]; then
    usage
    exit 0
fi

case "${1:-}" in
    --help|-h|help)
        usage
        exit 0
        ;;
esac

PYTHON_BIN="$(find_python)" || {
    cat >&2 <<'ERR'
neeldesk.sh: no Python interpreter found.

Install Python 3.12+ and re-run `./neeldesk.sh setup`, or set NEELDESK_PYTHON
to an existing interpreter. Ubuntu/Debian:

    sudo apt-get install -y python3.12 python3.12-venv

Windows users run `.\neeldesk.ps1` from PowerShell instead.
ERR
    exit 1
}

# --- Verify PYTHONPATH target exists before exec ------------------------------
if [ ! -d "$PYTHONPATH_DIR" ]; then
    printf 'neeldesk.sh: source directory not found: %s\n' "$PYTHONPATH_DIR" >&2
    printf 'This script must live in the NEELDESK repository root.\n' >&2
    exit 1
fi

export PYTHONPATH="$PYTHONPATH_DIR${PYTHONPATH:+:$PYTHONPATH}"
export PYTHONIOENCODING="${PYTHONIOENCODING:-utf-8}"
export PYTHONUTF8="${PYTHONUTF8:-1}"

# `exec` replaces this shell, so exit codes and Ctrl+C go straight to the CLI.
exec "$PYTHON_BIN" -m neeldesk.cli "$@"