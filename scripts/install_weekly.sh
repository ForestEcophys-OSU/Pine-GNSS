#!/bin/bash
# Installs the weekly analysis LaunchAgent. Run once, from the repo root.
#
#   ./scripts/install_weekly.sh          install / reinstall
#   ./scripts/install_weekly.sh remove   uninstall

set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LABEL="com.metolius.gnssweekly"
DEST="$HOME/Library/LaunchAgents/$LABEL.plist"

if [ "${1:-}" = "remove" ]; then
    launchctl bootout "gui/$UID/$LABEL" 2>/dev/null || true
    rm -f "$DEST"
    echo "Removed $LABEL"
    exit 0
fi

mkdir -p "$HOME/Library/LaunchAgents" "$REPO/logs"
chmod +x "$REPO/scripts/run_weekly.sh"

sed "s|/Users/CHANGEME/Pine-GNSS|$REPO|g" \
    "$REPO/scripts/launchd/com.metolius.gnssweekly.plist" > "$DEST"
plutil -lint "$DEST" >/dev/null

launchctl bootout "gui/$UID/$LABEL" 2>/dev/null || true
launchctl bootstrap "gui/$UID" "$DEST"
launchctl enable "gui/$UID/$LABEL"

echo "Installed: $DEST"
echo "Tries every night at 01:30; runs the full chain once a week (see run_weekly.sh)."
echo
echo "  launchctl list | grep $LABEL                 # is it loaded"
echo "  launchctl kickstart -k gui/$UID/$LABEL       # fire it now (daytime: only checks access)"
echo "  tail logs/weekly_schedule.log                # what each night decided"
echo "  ./scripts/install_weekly.sh remove                   # uninstall"
