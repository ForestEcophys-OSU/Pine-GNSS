#!/bin/bash
# Wrapper for manual and scheduled runs. Lives at the repo root.
#
#   ./scripts/run_gnss.sh --receiver J      # log to file and console
#   ./scripts/run_gnss.sh                   # all receivers
#
# Uses the venv interpreter by absolute path, so launchd and cron work without
# activation or a shell profile. Prevents sleep while running, and refuses to
# start if another run is already going.

set -uo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV_PY="$REPO/.venv/bin/python"
SCRIPT="$REPO/Python/py_source/gnss_pull.py"
CONFIG="$REPO/receivers.yaml"
LOGFILE="$REPO/logs/pull.log"
mkdir -p "$REPO/logs"
LOCKDIR="$REPO/.gnss.lock"

for f in "$VENV_PY" "$SCRIPT" "$CONFIG"; do
    if [ ! -e "$f" ]; then
        echo "Missing: $f" >&2
        exit 1
    fi
done

# --- single instance ------------------------------------------------------
# mkdir is atomic, so this is a safe lock even if two runs start together.
if ! mkdir "$LOCKDIR" 2>/dev/null; then
    OLD=$(cat "$LOCKDIR/pid" 2>/dev/null || echo "")
    if [ -n "$OLD" ] && kill -0 "$OLD" 2>/dev/null; then
        echo "$(date '+%F %T') already running as PID $OLD, skipping" >> "$LOGFILE"
        exit 0
    fi
    # Stale lock from a killed run.
    rm -rf "$LOCKDIR"
    mkdir "$LOCKDIR" || exit 1
fi
echo $$ > "$LOCKDIR/pid"
trap 'rm -rf "$LOCKDIR"' EXIT INT TERM

# --- keep the Mac awake for the duration ----------------------------------
CAFFEINATE=""
command -v caffeinate >/dev/null 2>&1 && CAFFEINATE="caffeinate -i"

# --- rotate the log if it has grown large ---------------------------------
if [ -f "$LOGFILE" ] && [ "$(wc -c < "$LOGFILE")" -gt 5000000 ]; then
    mv "$LOGFILE" "$LOGFILE.1"
fi

# Log to file always; also to the console when run interactively.
run() {
    echo "=== $(date '+%Y-%m-%d %H:%M:%S %Z') start: $* ==="
    $CAFFEINATE "$VENV_PY" "$SCRIPT" --config "$CONFIG" "$@"
    echo "=== $(date '+%Y-%m-%d %H:%M:%S %Z') exit $? ==="
}

if [ -t 1 ]; then
    run "$@" 2>&1 | tee -a "$LOGFILE"
else
    run "$@" >> "$LOGFILE" 2>&1
fi