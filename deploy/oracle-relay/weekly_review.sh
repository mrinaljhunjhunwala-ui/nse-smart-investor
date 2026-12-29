#!/usr/bin/env bash
# deploy/oracle-relay/weekly_review.sh — Sunday deep review (run by nse-job@weekly-review).
# Claude (owner's Pro login, no API billing) reads the week's day reports, analyses and
# memory.md, writes data/reports/week-YYYY-MM-DD.md and sends it to Telegram.
set -uo pipefail
cd /opt/nse-jobs
PY=/opt/nse-jobs/.venv-jobs/bin/python
DIR=/opt/nse-jobs/data/reports
ANALYST_HOME=/var/lib/nse-analyst
CLAUDE="$ANALYST_HOME/.local/bin/claude"
DAY=$(TZ=Asia/Kolkata date +%F)
OUT="$DIR/week-$DAY.md"
[ -x "$CLAUDE" ] || { echo "Claude not installed for the analyst; skipping"; exit 0; }
files=$(find "$DIR" -maxdepth 1 -name '20*.md' -mtime -7 | sort)
[ -n "$files" ] || { echo "no reports this week"; exit 0; }
prompt="You are the weekly reviewer for a personal NSE (Indian stock market) screening app. The owner is not a coder or trader: plain words, no jargon. Below are MEMORY (lasting facts) and this week's daily job reports and analyses (with calibration numbers).
Write, in under 450 words: 1) did the app's BUY / AVOID calls work this week vs the Nifty, with the numbers; 2) the repeat problems (jobs or data) and their likely cause; 3) the 3 most useful changes to make next, each with the evidence; 4) anything that needs the owner's decision. Do not invent numbers."
out=$( { echo "=== MEMORY ==="; cat "$DIR/memory.md" 2>/dev/null; for f in $files; do echo; echo "=== $(basename "$f") ==="; cat "$f"; done; } \
       | (cd "$ANALYST_HOME" && HOME="$ANALYST_HOME" timeout 15m "$CLAUDE" -p --model opus "$prompt") 2>&1 )
rc=$?
[ $rc -eq 0 ] && [ -n "$out" ] || { echo "weekly review failed: $(echo "$out" | tail -n 3)"; exit 1; }
printf '%s\n' "# Weekly review $DAY" "" "$out" > "$OUT"
echo "written: $OUT"
copied=0
"$PY" scripts/save_report_copy.py "$OUT" || copied=1
"$PY" - "$OUT" <<'EOF2'
import sys
from utils.telegram import TelegramAlerter
text = open(sys.argv[1], encoding="utf-8").read()
t = TelegramAlerter(model=True)
for i in range(0, len(text), 3800):
    t.send_text(text[i:i + 3800])
EOF2
[ "$copied" -eq 0 ] || { echo "report copy to the database failed"; exit 1; }
