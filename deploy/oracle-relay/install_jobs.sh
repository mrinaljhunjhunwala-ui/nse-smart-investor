#!/usr/bin/env bash
# deploy/oracle-relay/install_jobs.sh — install or update the scheduled jobs that moved from
# GitHub Actions / cron-job.org to this VM. Safe to run again (it is how you update too).
#
#   sudo bash install_jobs.sh                  # install / update; timers left as they are
#   sudo ENABLE_TIMERS=1 bash install_jobs.sh  # also switch the timers on (see README first:
#                                              # turn the matching cron-job.org jobs off)
#
# Uses its own checkout (/opt/nse-jobs) and venv, so the relay, Postgres, backup, keepbusy and
# EOD services are never touched. Secrets come from the relay's /etc/nse-price-relay.env;
# timers are only switched on when every key in REQUIRED is filled in there.
set -euo pipefail

REPO_URL="${REPO_URL:-https://github.com/mrinaljhunjhunwala-ui/nse-smart-investor.git}"
BRANCH="${BRANCH:-main}"   # a PR branch only for testing; nse-job-update follows main
DIR=/opt/nse-jobs
VENV="$DIR/.venv-jobs"
ENV_FILE=/etc/nse-price-relay.env
SVC_USER=nserelay
SRC="$DIR/deploy/oracle-relay"
JOBS="update preopen market-alerts top-picks intraday-watchlist tomorrow-watchlist price-store weekly-digest day-report weekly-review canary filings lab-daily lab-fundamentals eod-refresh"
REQUIRED="DATABASE_URL TELEGRAM_BOT_TOKEN TELEGRAM_CHAT_ID UPSTOX_ANALYTICS_TOKEN"

[ "$(id -u)" -eq 0 ] || { echo "Please run with sudo:  sudo bash $0" >&2; exit 1; }
id -u "$SVC_USER" >/dev/null 2>&1 || { echo "Run setup.sh first (no $SVC_USER user)" >&2; exit 1; }
[ -f "$ENV_FILE" ] || { echo "Run setup.sh first (no $ENV_FILE)" >&2; exit 1; }

echo "==> Code in $DIR"
if [ ! -d "$DIR/.git" ]; then
  git clone --quiet --depth 50 "$REPO_URL" "$DIR"
fi
mkdir -p "$DIR/data"
chown -R "$SVC_USER:$SVC_USER" "$DIR"
sudo -u "$SVC_USER" git -C "$DIR" fetch --quiet origin "$BRANCH"
sudo -u "$SVC_USER" git -C "$DIR" checkout --quiet --force -B main FETCH_HEAD

echo "==> Python venv (full requirements.txt)"
[ -x "$VENV/bin/python" ] || sudo -u "$SVC_USER" python3 -m venv "$VENV"
sudo -u "$SVC_USER" "$VENV/bin/pip" install --quiet --no-cache-dir --upgrade pip
sudo -u "$SVC_USER" "$VENV/bin/pip" install --quiet --no-cache-dir --prefer-binary -r "$DIR/requirements.txt"

echo "==> Day-report access: job logs, and a home for the optional Claude analyst"
usermod -aG systemd-journal "$SVC_USER"
install -d -o "$SVC_USER" -g "$SVC_USER" -m 700 /var/lib/nse-analyst

echo "==> systemd units"
install -m 644 "$SRC/nse-job@.service" "$SRC/nse-job-failed@.service" /etc/systemd/system/
for j in $JOBS; do install -m 644 "$SRC/nse-job-$j.timer" /etc/systemd/system/; done
systemctl daemon-reload

missing=""
for k in $REQUIRED; do grep -Eq "^$k=.+" "$ENV_FILE" || missing="$missing $k"; done
if [ -n "$missing" ]; then
  echo "==> Timers NOT switched on. Add these to $ENV_FILE first:$missing"
elif [ "${ENABLE_TIMERS:-0}" = "1" ]; then
  for j in $JOBS; do systemctl enable --now "nse-job-$j.timer" >/dev/null 2>&1; done
  echo "==> Timers on:  systemctl list-timers 'nse-job-*'"
else
  echo "==> Installed. Timers not switched on (re-run with ENABLE_TIMERS=1)."
fi
echo "Done."
