#!/usr/bin/env bash
# deploy/oracle-relay/day_report.sh — the evening logbook (run by nse-job@day-report).
# 1. Writes data/reports/YYYY-MM-DD.md: every VM job's runs, result and last output lines.
# 2. If the Claude Code CLI is logged in (owner's Pro plan, no API billing) as the analyst,
#    asks it to read the report plus data/reports/memory.md and write YYYY-MM-DD-analysis.md
#    and an updated memory.md.  3. Sends the analysis (or the plain report) to Telegram.
# Reports stay on the VM forever; paste any of them into any chat to ask about a day.
set -uo pipefail

cd /opt/nse-jobs
PY=/opt/nse-jobs/.venv-jobs/bin/python
DIR=/opt/nse-jobs/data/reports
DAY=$(TZ=Asia/Kolkata date +%F)
REPORT="$DIR/$DAY.md"
ANALYSIS="$DIR/$DAY-analysis.md"
MEMORY="$DIR/memory.md"
JOBS="update preopen market-alerts top-picks intraday-watchlist tomorrow-watchlist price-store weekly-digest"
# The analyst's own home, so it never loads the repo's CLAUDE.md or hooks.
ANALYST_HOME=/var/lib/nse-analyst
CLAUDE="$ANALYST_HOME/.local/bin/claude"
mkdir -p "$DIR"

# Free calibration numbers (no AI): how the logged calls did vs the Nifty.
CALIB="$DIR/$DAY-calibration.txt"
timeout 15m "$PY" scripts/calibration_report.py > "$CALIB" 2>&1 || echo "(calibration report failed)" >> "$CALIB"
MOVERS="$DIR/$DAY-movers.txt"
timeout 5m "$PY" scripts/missed_movers.py > "$MOVERS" 2>&1 || echo "(missed-movers report failed)" >> "$MOVERS"
# Main vs Lab against the average stock (free, no AI), so it no longer depends on the owner's laptop.
MAINLAB="$DIR/$DAY-mainlab.txt"
SUMMARY="$DIR/mainlab_summary.json"   # read by the small box on Command Centre
SHORT="$DIR/$DAY-mainlab-short.txt"   # sent on Telegram as its own message
rm -f "$SUMMARY" "$SHORT"
timeout 10m "$PY" tools/main_vs_lab.py --json "$SUMMARY" --short-file "$SHORT" > "$MAINLAB" 2>&1 || echo "(Main vs Lab report failed)" >> "$MAINLAB"

{
  echo "# NSE Smart Investor — VM day report $DAY"
  echo
  for j in $JOBS; do
    log=$(journalctl -u "nse-job@$j" --since "$DAY 00:00" -o cat --no-pager 2>/dev/null)
    runs=$(echo "$log" | grep -c "^Starting nse-job@" || true)
    fails=$(journalctl -u "nse-job@$j" --since "$DAY 00:00" --no-pager 2>/dev/null | grep -c "Failed with result" || true)
    echo "## $j — runs: $runs, failed: $fails"
    if [ -n "$log" ]; then
      echo '```'
      echo "$log" | grep -v "^$" | tail -n 25
      echo '```'
    else
      echo "(did not run today)"
    fi
    echo
  done
  echo "## Calibration (how the app's calls did)"
  echo '```'
  tail -n 80 "$CALIB"
  echo '```'
  echo
  echo "## Main vs Lab (against the average stock)"
  cat "$MAINLAB"
  echo
  echo "## Big movers: caught or missed"
  echo '```'
  cat "$MOVERS"
  echo '```'
  echo
  echo "## Server"
  echo '```'
  free -m | head -2; df -h / | tail -1
  echo '```'
} > "$REPORT"
echo "report written: $REPORT"

send="$REPORT"
if [ -x "$CLAUDE" ] && [ -d "$ANALYST_HOME/.claude" ]; then
  touch "$MEMORY"
  prompt="You are the daily analyst for a personal NSE (Indian stock market) screening app. The owner is not a coder or trader: write in plain words, no jargon.
Below are (1) MEMORY: facts learned on earlier days, and (2) today's VM job report.
Write, in under 300 words: what ran and what failed (and the likely reason), anything in the numbers that looks wrong, what today's picks/alerts were, which big movers the app missed and the most common reason, what the calibration numbers say (are BUY calls beating the Nifty, is anything getting better or worse versus MEMORY), and what to watch tomorrow. The Main vs Lab comparison is sent separately: do not repeat it. Do not invent numbers that are not in the report.
Then a line containing only === MEMORY === followed by the updated MEMORY: the old facts that still matter plus today's new lasting facts, at most 40 short bullet lines, each starting with a date."
  out=$( { echo "=== MEMORY ==="; cat "$MEMORY"; echo; echo "=== TODAY ==="; cat "$REPORT"; } \
         | (cd "$ANALYST_HOME" && HOME="$ANALYST_HOME" timeout 10m "$CLAUDE" -p --model sonnet "$prompt") 2>&1 )
  if [ $? -eq 0 ] && echo "$out" | grep -q "^=== MEMORY ===$"; then
    echo "$out" | sed '/^=== MEMORY ===$/,$d' > "$ANALYSIS"
    echo "$out" | sed '1,/^=== MEMORY ===$/d' > "$MEMORY.new" && mv "$MEMORY.new" "$MEMORY"
    send="$ANALYSIS"
    echo "analysis written: $ANALYSIS"
  else
    echo "analyst skipped: $(echo "$out" | tail -n 3)"
  fi
fi

# Copy the written notes into the database, which is backed up off this VM every night.
copied=0
"$PY" scripts/save_report_copy.py "$REPORT" "$ANALYSIS" "$MEMORY" "$SUMMARY" || copied=1

# Telegram caps a message at 4096 characters: send in pieces.
"$PY" - "$send" "$SHORT" <<'EOF'
import os, sys
from utils.telegram import TelegramAlerter
text = open(sys.argv[1], encoding="utf-8").read()
t = TelegramAlerter(model=True)
if os.path.isfile(sys.argv[2]):
    t.send_text(open(sys.argv[2], encoding="utf-8").read())
for i in range(0, len(text), 3800):
    t.send_text(text[i:i + 3800])
EOF
[ "$copied" -eq 0 ] || { echo "report copy to the database failed"; exit 1; }
