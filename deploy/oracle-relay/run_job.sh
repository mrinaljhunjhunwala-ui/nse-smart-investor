#!/usr/bin/env bash
# deploy/oracle-relay/run_job.sh <job> — the scheduled jobs that used to be triggered on
# GitHub Actions by cron-job.org, run on the VM by nse-job@<job>.service and its timer.
# Each job runs the same command as its .github/workflows/*.yml file, with the same time
# limit. The scripts keep their own guards (market hours, trading day, once-a-day dedup).
# Runs in its own checkout /opt/nse-jobs with its own venv, so the relay is never touched.
set -uo pipefail

cd /opt/nse-jobs
PY=/opt/nse-jobs/.venv-jobs/bin/python
LOCK=/opt/nse-jobs/data/.heavy-job.lock
JOB="${1:?usage: run_job.sh <job>}"
# Angel One is unreachable from this VM (TCP timeouts, 24 Nov); each login try costs ~45 s
# and pushed catalyst-preopen past its 5 min limit (7 Dec). Upstox/Yahoo serve every job.
export ANGEL_DISABLED=1

# Heavy scans take turns (one at a time on 1 OCPU / 6 GB); wait up to 20 min for the lock.
heavy() { flock -w 1200 "$LOCK" timeout "$@"; }
# Multi-step jobs: every step runs (like continue-on-error), the unit fails if any did.
rc=0
step() { "$@" || { echo "    step failed (exit $?): $*"; rc=1; }; }

case "$JOB" in
  market-alerts)       timeout 8m "$PY" alerts/check_alerts.py ;;
  top-picks)
    # The lab's strong-close book picks from live prices first: it acts only in the 15:15 run (15:05-15:28 IST)
    # and exits at once otherwise, so it needs no timer of its own. Light (one batch quote), so no heavy lock.
    step timeout 5m "$PY" scripts/lab_close_pick.py
    step heavy 20m "$PY" scripts/warm_top_picks.py
    ;;
  preopen)
    # warm-preopen-scan.yml: steps run even if an earlier one failed (continue-on-error).
    step heavy 10m "$PY" scripts/warm_top_picks.py
    step timeout 5m "$PY" alerts/check_alerts.py --mode=morning-digest
    step timeout 5m "$PY" alerts/check_alerts.py --mode=catalyst-preopen
    step heavy 10m "$PY" scripts/warm_tomorrow_watchlist.py
    ;;
  intraday-watchlist)  timeout 30m "$PY" alerts/check_alerts.py --mode=intraday-watchlist ;;
  weekly-digest)       timeout 30m "$PY" alerts/check_alerts.py --mode=weekly-digest ;;
  tomorrow-watchlist)
    # warm_tomorrow_watchlist.yml: every step runs even if the scan failed.
    step heavy 25m "$PY" scripts/warm_tomorrow_watchlist.py
    step timeout 5m "$PY" alerts/check_alerts.py --mode=tomorrow-watchlist
    step timeout 5m "$PY" alerts/check_alerts.py --mode=weekly-scorecard
    step timeout 10m "$PY" alerts/check_alerts.py --mode=eod-scorecard
    step timeout 10m "$PY" alerts/check_alerts.py --mode=portfolio-posture --always
    ;;
  price-store)         heavy 45m "$PY" scripts/warm_price_store.py --telegram ;;
  update)
    # Follow main (data files are untracked, so a hard reset is safe; same as setup.sh).
    # Reinstall packages only when requirements.txt changed.
    old=$(git rev-parse HEAD)
    git fetch --quiet origin main && git reset --quiet --hard FETCH_HEAD || exit 1
    if ! git diff --quiet "$old" HEAD -- requirements.txt; then
      "$PY" -m pip install --quiet --no-cache-dir --prefer-binary -r requirements.txt || exit 1
    fi
    echo "code at $(git rev-parse --short HEAD)"
    ;;
  day-report)
    # The main app's evening grading rides here first (no extra timer to install; this is the
    # latest installed job after the close): FII/DII, then the ledger's 1/5/20-day returns, so the
    # day report and the laptop's ~20:30 calibration see today's results. Stock and Nifty returns
    # fill now; average-stock returns wait for the 19:45 NSE downloads and fill on the next run.
    # No heavy lock: waiting on it could push the whole job past the unit's 75 min cap.
    step timeout 5m "$PY" -c "from analysis.fii_dii import refresh; print(refresh(force=True))"
    step timeout 15m "$PY" tools/backfill_ledger.py
    # The evening news reader rides on the 19:00 day report, so it needs no extra timer on the VM.
    step timeout 20m "$PY" alerts/check_alerts.py --mode=news-evening
    step timeout 40m bash deploy/oracle-relay/day_report.sh
    ;;
  news-evening)        timeout 20m "$PY" alerts/check_alerts.py --mode=news-evening ;;
  weekly-review)       timeout 25m bash deploy/oracle-relay/weekly_review.sh ;;
  filings)
    step timeout 5m "$PY" alerts/check_alerts.py --mode=filings
    step timeout 20m "$PY" alerts/check_alerts.py --mode=filings-enrich
    ;;
  eod-refresh)
    # Optional extra slot (20:15 / 22:15) for the grading that day-report already runs at 19:00.
    # refresh-eod-data.yml's own steps (GitHub's timer fired hours late; it stays as a backup).
    # The NSE downloads it skips run in nse-eod-refresh.service. Both steps only fill what is
    # missing, so a second run (22:15, or GitHub's) changes nothing already filled.
    step timeout 5m "$PY" -c "from analysis.fii_dii import refresh; print(refresh(force=True))"
    step heavy 20m "$PY" tools/backfill_ledger.py
    ;;
  lab-daily)           heavy 25m "$PY" scripts/lab_daily.py ;;
  # Network-bound (one Screener page every 3 s, ~1 h), so it does not take the heavy lock.
  lab-fundamentals)    timeout 150m "$PY" scripts/lab_fundamentals.py ;;
  canary)              timeout 15m "$PY" scripts/provider_canary.py --telegram ;;
  notify-failed)
    # OnFailure= of nse-job@<name>: one plain Telegram line.
    "$PY" -c 'import sys, datetime as d; from utils.telegram import TelegramAlerter as T
t = d.datetime.now(d.timezone(d.timedelta(hours=5, minutes=30))).strftime("%d %b %H:%M IST")
T(model=True).send_text(f"VM job {sys.argv[1]} failed at {t}")' "${2:-?}"
    ;;
  *) echo "unknown job: $JOB" >&2; exit 2 ;;
esac
exit "$rc"
