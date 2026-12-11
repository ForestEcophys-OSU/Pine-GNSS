#!/bin/zsh
# Weekly GNSS-VOD run: pull new data, preprocess, VOD, all analyses, and a
# fresh report (overwrites last week's), then copy everything to Box.
#
#   ./scripts/run_weekly.sh            what the schedule runs: only at night, and only
#                              if the last successful run is 6+ days old
#   ./scripts/run_weekly.sh --force    run now, whatever the time or the last run
#   ./scripts/run_weekly.sh --force --no-pull     skip the receiver downloads
#   ./scripts/run_weekly.sh --check    check Box access and the venv, then stop
#
# Report: ~/gnss_staging/vod/Me4/report/Me4_weekly_report.html, copied to Box
#         .../VOD/Data/GNSS/vod/Me4/report/
# Log:    logs/weekly_latest.log (the run before: logs/weekly_previous.log)
#
# Scheduled by install_weekly.sh (launchd, every night at 01:30; this script
# decides whether a week has passed). Each step logs "STEP ... exit N".

REPO="${0:A:h:h}"
cd "$REPO" || exit 1
PY="$REPO/.venv/bin/python"
SRC="$REPO/Python/py_source"
SITE=Me4
METADATA="$REPO/Me4_Metadata.csv"
PULL_RECEIVERS=(H I MC MD)      # network receivers at Me4: one modem, pulled one at a time
SINCE=2026-05-20                # preprocess only days from here on (start of the current
                                # deployment); older periods are a one-off backfill
VOD=~/gnss_staging/vod
BOX=~/Library/CloudStorage/Box-Box/Project_MetoliusGNSS/VOD/Data/GNSS
NIGHT_START=20                  # local hour the night window opens ...
NIGHT_END=6                     # ... and closes
MIN_DAYS=6                      # days since the last successful run
STAMP="$REPO/logs/.weekly_last_success"
LOCK="$REPO/.weekly.lock"
LOG="$REPO/logs/weekly_latest.log"

FORCE=0; PULL=1; CHECK=0
for a in "$@"; do
  case $a in
    --force) FORCE=1 ;;
    --no-pull) PULL=0 ;;
    --check) CHECK=1 ;;
    *) echo "unknown option $a" >&2; exit 2 ;;
  esac
done
mkdir -p "$REPO/logs"
say() { echo "$(date '+%F %T') $*" >> "$REPO/logs/weekly_schedule.log"; }

# --- checks that also run on --check -----------------------------------------
if ! ls "$BOX/$SITE" >/dev/null 2>&1; then
  say "cannot read Box at $BOX (Box Drive not running, or no Full Disk Access): stopped"
  echo "cannot read $BOX" >&2; exit 1
fi
[ -x "$PY" ] || { say "no venv interpreter at $PY: stopped"; exit 1; }
if (( CHECK )); then say "check ok: Box readable, venv present"; echo "check ok"; exit 0; fi

# --- is it time? ---------------------------------------------------------------
if (( ! FORCE )); then
  h=$(date +%H); h=$((10#$h))
  if (( h < NIGHT_START && h >= NIGHT_END )); then
    say "outside the night window (${NIGHT_START}:00-${NIGHT_END}:00), skipped"; exit 0
  fi
  if [ -f "$STAMP" ] && [ -n "$(find "$STAMP" -mtime -${MIN_DAYS} 2>/dev/null)" ]; then
    say "last successful run $(date -r "$STAMP" '+%F %H:%M'), less than $MIN_DAYS days ago, skipped"; exit 0
  fi
fi

# --- one at a time, and keep the Mac awake ------------------------------------
if ! mkdir "$LOCK" 2>/dev/null; then
  if kill -0 "$(cat "$LOCK/pid" 2>/dev/null)" 2>/dev/null; then say "already running, skipped"; exit 0; fi
  rm -rf "$LOCK"; mkdir "$LOCK" || exit 1
fi
echo $$ > "$LOCK/pid"
trap 'rm -rf "$LOCK"' EXIT INT TERM
caffeinate -i -w $$ &

[ -f "$LOG" ] && mv "$LOG" "$REPO/logs/weekly_previous.log"
exec >"$LOG" 2>&1
say "started (log: $LOG)"
FAILED=0
step() { echo "=== STEP $1 start $(date '+%F %T')"; shift; "$@"; local rc=$?;
         echo "=== STEP exit $rc $(date '+%T')"; (( rc )) && FAILED=1; return 0; }

# 1. pull new files from the network receivers (second pass resumes interrupted transfers)
if (( PULL )); then
  for r in $PULL_RECEIVERS; do
    step "pull $r" $PY $SRC/gnss_pull.py --config receivers.yaml --receiver $r
  done
  for r in $PULL_RECEIVERS; do
    step "pull retry $r" $PY $SRC/gnss_pull.py --config receivers.yaml --receiver $r
  done
fi

# 2. preprocess every receiver in the metadata from $SINCE on (done files are skipped)
step "preprocess" $PY $SRC/gnss_process.py preprocess --metadata $METADATA --since $SINCE

# 3. VOD for every forest receiver in the metadata, from $SINCE on
step "gnss_vod" $PY $SRC/gnss_vod.py --metadata $METADATA --vod-dir $VOD --since $SINCE

# 4. analyses and the report
step "analyses and report" $PY $SRC/gnss_weekly_report.py --metadata $METADATA \
     --site $SITE --vod-dir $VOD --run-log $LOG

# 5. copy everything to Box
step "copy to Box" rsync -a $VOD/$SITE/ $BOX/vod/$SITE/

# 6. refresh the website data (docs/data); publishing it is a git commit + push
step "website figures" $PY $SRC/gnss_site_data.py --metadata $METADATA --site $SITE --vod-dir $VOD
step "lab viewer data" $PY $SRC/gnss_viewer_data.py --metadata $METADATA --site $SITE --vod-dir $VOD

REPORT=$VOD/$SITE/report/${SITE}_weekly_report.html
if [ -f "$REPORT" ] && [ -n "$(find "$REPORT" -mmin -240)" ]; then
  touch "$STAMP"
  say "finished: report $REPORT ($( (( FAILED )) && echo 'some steps failed, see log' || echo 'all steps ok'))"
else
  say "finished WITHOUT a new report, see $LOG; will retry next night"
fi
echo "ALL DONE $(date '+%F %T')"
