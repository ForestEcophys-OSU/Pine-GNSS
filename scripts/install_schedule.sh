#!/bin/bash
# Installs the daily LaunchAgent. Run once, from the repo root.
#
#   ./scripts/install_schedule.sh          install / reinstall
#   ./scripts/install_schedule.sh remove   uninstall

set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LABEL="com.metolius.gnsspull"
DEST="$HOME/Library/LaunchAgents/$LABEL.plist"

if [ "${1:-}" = "remove" ]; then
    launchctl bootout "gui/$UID/$LABEL" 2>/dev/null || true
    rm -f "$DEST"
    echo "Removed $LABEL"
    exit 0
fi

mkdir -p "$HOME/Library/LaunchAgents"

# Substitute the real repo path into the template.
sed "s|/Users/CHANGEME/Pine-GNSS|$REPO|g" \
    "$REPO/scripts/launchd/com.metolius.gnsspull.plist" > "$DEST"

plutil -lint "$DEST" >/dev/null

launchctl bootout "gui/$UID/$LABEL" 2>/dev/null || true
launchctl bootstrap "gui/$UID" "$DEST"
launchctl enable "gui/$UID/$LABEL"

echo "Installed: $DEST"
echo "Runs daily at 08:00 while you are logged in."
echo
echo "  launchctl list | grep $LABEL      # is it loaded"
echo "  launchctl kickstart -k gui/$UID/$LABEL   # run it now, to test"
echo "  ./scripts/install_schedule.sh remove      # uninstall"