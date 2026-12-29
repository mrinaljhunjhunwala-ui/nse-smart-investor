# Live price relay on Oracle Cloud (free)

**Why:** Angel One only answers your SmartAPI app ("ShagStocks") from the static IP address
you registered. Streamlit Cloud and GitHub change IP all the time, so the app's "live" prices
come from Yahoo, which can lag about 15 minutes. This guide sets up a tiny always-free
computer at Oracle with an IP address that never changes. You register that IP with Angel
One. The computer then fetches live prices from Angel every 20 seconds during market hours and
saves them in your database, and the app reads them from there.

You need about an hour, a credit or debit card (Oracle checks it but the Always Free
resources cost nothing), and your Angel One SmartAPI details. Everything is done in a web
browser; you do not need to install anything on Windows.

---

## 1. Create the Oracle Cloud account

1. Go to <https://www.oracle.com/cloud/free/> and click **Start for free**.
2. Fill in the form. For **Home Region** pick **India West (Mumbai)** or
   **India South (Hyderabad)**. You cannot change the home region later.
3. Verify your card (a small temporary hold may appear) and wait for the "account is ready"
   email. Then sign in at <https://cloud.oracle.com>.

## 2. Create the computer (a "VM instance")

1. In the menu (☰ top left): **Compute → Instances → Create instance**.
2. **Name:** `nse-relay`.
3. **Image and shape → Edit:**
   - Image: **Canonical Ubuntu 24.04** (22.04 is fine too).
   - Shape: **Ampere → VM.Standard.A1.Flex** with 1 OCPU and 6 GB memory (Always Free).
     If Oracle says it is out of capacity, choose **Specialty and previous generation →
     VM.Standard.E2.1.Micro** instead (also Always Free; the setup script adds swap
     memory so it copes).
4. **Networking:** keep the default new virtual cloud network and **Assign a public IPv4
   address** (you will swap it for a reserved one in step 3).
5. **Add SSH keys:** choose **Generate a key pair for me** and click **Save private key**
   (keep the file somewhere safe; you will probably never need it, because you will use
   Cloud Shell).
6. Click **Create** and wait until the instance shows **Running**.

## 3. Give it an IP address that never changes

An ordinary public IP can change if the VM is stopped. A **reserved** IP stays yours.

1. Open the instance → **Attached VNICs** (under Resources) → click the VNIC name →
   **IPv4 Addresses** → on the primary private IP click **⋮ → Edit**.
2. Under **Public IP type** choose **No public IP**, click **Update** (this drops the
   temporary IP).
3. Click **⋮ → Edit** again, choose **Reserved public IP → Create new reserved IP**, name it
   `nse-relay-ip`, click **Update**.
4. Write down the IP address now shown (for example `140.238.x.x`). This is the address you
   give Angel One.

(You can also create it first under **Networking → IP Management → Reserved Public IPs** and
then pick it in step 3.)

**No inbound ports need opening.** The relay only makes outgoing connections.

## 4. Open a terminal to the VM in your browser

1. In the Oracle console, click the **Cloud Shell** icon (`>_`, top right). A terminal opens at
   the bottom of the page.
2. Upload the private key you saved in step 2: Cloud Shell menu (⚙ / ☰) → **Upload** → pick
   the `.key` file. Then type (replace the IP and file name):

   ```bash
   chmod 600 ssh-key-*.key
   ssh -i ssh-key-*.key ubuntu@YOUR.RESERVED.IP
   ```

   Answer `yes` to the fingerprint question. The prompt changes to `ubuntu@nse-relay`.

   (Windows alternative: Windows 10/11 has `ssh` built in. Open PowerShell and run the same
   `ssh -i C:\path\to\ssh-key.key ubuntu@YOUR.RESERVED.IP`.)

## 5. Install the relay

Still in that terminal (on the VM), paste:

```bash
REF=<commit-sha>   # pin a reviewed commit, not main
curl -fsSLo setup.sh https://raw.githubusercontent.com/mrinaljhunjhunwala-ui/nse-smart-investor/$REF/deploy/oracle-relay/setup.sh
less setup.sh            # read it before running as root
sudo bash setup.sh
```

It takes a few minutes. It ends with "Not started yet: put your secrets in
/etc/nse-price-relay.env".

## 6. Put your secrets in

```bash
sudo nano /etc/nse-price-relay.env
```

Fill in after each `=` (no spaces, no quotes):

| Line | What to put |
|---|---|
| `ANGEL_API_KEY` | The API key of the **ShagStocks** SmartAPI app (same as your Streamlit `[angel_one] api_key`) |
| `ANGEL_CLIENT_ID` | Your Angel One client ID |
| `ANGEL_PASSWORD` | Your Angel One login PIN |
| `ANGEL_TOTP_SECRET` | The TOTP secret (the long code from enabling TOTP, not the 6 digits) |
| `DATABASE_URL` | Exactly the same `DATABASE_URL` as in your Streamlit / GitHub secrets |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | Optional: remove the `#` and fill in to get one message a day if the relay gets no prices |
| `TELEGRAM_MODEL_BOT_TOKEN` (`TELEGRAM_MODEL_CHAT_ID` only for a different chat) | Optional second bot ("Model report"): day report, weekly review and job-failure notes go there. Without it they stay on the bot above |

Save with **Ctrl+O, Enter**, exit with **Ctrl+X**. The file is readable only by the
administrator (permission 600) and never leaves the VM.

## 7. Register the IP with Angel One

1. Go to <https://smartapi.angelbroking.com> (or smartapi.angelone.in) → sign in →
   **My Apps** → **ShagStocks** → **Edit**.
2. In **Secondary Static IP**, enter the reserved IP from step 3. Leave the primary one as it is.
3. Save. Angel lets you change these IPs **once a week**, so double-check the number first.

## 8. Start it

```bash
sudo systemctl restart nse-price-relay
sudo journalctl -u nse-price-relay -f
```

During market hours (Mon–Fri 09:08–15:35 India time, NSE holidays excluded) you should see a
line every 20 seconds such as:

```
tick 10:31:20 IST · 112/115 quotes · 1.4 s · 9.6 KB
```

Outside market hours it says `market closed … sleeping, checking every minute`. That is
normal; the service stays on and wakes up by itself. Press **Ctrl+C** to stop watching (the
relay keeps running). It also starts by itself after a reboot.

If you see `0/115 quotes` with `forbidden` or `login refused`, the IP is not registered yet
(step 7) or a secret is wrong (step 6).

## 9. Check it in the app

During market hours:

- **Markets → Live Ticker:** the Feed box says **Source: Angel via relay, 12 s ago**.
- **My Portfolio:** under the top line, "Prices: live (Angel via relay, 12 s ago)."

If the relay stops during market hours, the app quietly goes back to Yahoo prices, and the
Market Alerts job sends one Telegram message that day: "Live price relay stopped at HH:MM".

## Updating later

Run the same command as step 5 again; it pulls the latest code and restarts the relay:

```bash
REF=<commit-sha>   # pin a reviewed commit, not main
curl -fsSLo setup.sh https://raw.githubusercontent.com/mrinaljhunjhunwala-ui/nse-smart-investor/$REF/deploy/oracle-relay/setup.sh
less setup.sh            # read it before running as root
sudo bash setup.sh
```

(or `cd /opt/nse-smart-investor && sudo git pull && sudo systemctl restart nse-price-relay`).

## Useful commands

| What | Command |
|---|---|
| Is it running? | `systemctl status nse-price-relay` |
| Live log | `sudo journalctl -u nse-price-relay -f` |
| Today's log | `sudo journalctl -u nse-price-relay --since today` |
| Restart | `sudo systemctl restart nse-price-relay` |
| Stop for good | `sudo systemctl disable --now nse-price-relay` |

## NSE end-of-day downloads

NSE's archive site refuses GitHub's servers (HTTP 403), so the VM also downloads the evening
NSE files: delivery %, F&O open interest, FII index futures and the option chain. A timer runs
them at **19:45 and 22:00 India time, Mon–Fri** and saves them in the same database. setup.sh
turns the timer on once the secrets file is filled in; nothing else to configure.

Then, in GitHub: **Settings → Secrets and variables → Actions → Variables → New repository
variable**, name `EOD_VIA_RELAY`, value `true`. The "Refresh EOD market data" job then skips
those four steps (it still does FII/DII cash flows and the verdict-ledger returns).

| What | Command |
|---|---|
| Next run times | `systemctl list-timers nse-eod-refresh` |
| Run it now | `sudo systemctl start nse-eod-refresh` |
| Last run's log | `sudo journalctl -u nse-eod-refresh -n 80` |

Each run fetches the latest trading day (set `EOD_DAYS=3` in the secrets file to backfill more) and takes about 15–40 minutes, mostly database writes.

## The app's database (Postgres on this VM)

Since Nov 2026 the app's database runs on this VM instead of Neon. Neon's free plan allows
about 5 GB of data transfer a month and locked the database twice; Oracle's Always Free
allowance is about 10 TB. **Keep this account Always Free**: no upgrade, no paid shapes, until
the model's results justify paying for anything.

Set up (or re-run safely) with:

```bash
REF=<commit-sha>   # pin a reviewed commit, not main
curl -fsSLo postgres_setup.sh https://raw.githubusercontent.com/mrinaljhunjhunwala-ui/nse-smart-investor/$REF/deploy/oracle-relay/postgres_setup.sh
less postgres_setup.sh            # read it before running as root
sudo bash postgres_setup.sh
```

It installs PostgreSQL, creates the `nse` database and `nse_app` user with a generated
password, accepts only encrypted password logins from outside, opens port 5432 in the VM
firewall and backs the database up every night at 01:30 IST (7 days kept in
`/var/backups/nse-postgres`). The connection URL is in `/etc/nse-postgres.url` (root only);
that is the `DATABASE_URL` for Streamlit, GitHub and `/etc/nse-price-relay.env`.

In the Oracle console, port 5432 must also be open: **Networking → Virtual cloud networks →**
your VCN **→ Security Lists → Default Security List → Add Ingress Rules**: source
`0.0.0.0/0`, TCP, destination port `5432`.

| What | Command |
|---|---|
| Is it running? | `systemctl status postgresql` |
| Backups | `ls -lh /var/backups/nse-postgres` |
| Back up now | `sudo systemctl start nse-pg-backup` |
| Restore a backup | `sudo -u postgres pg_restore -d nse --clean /var/backups/nse-postgres/nse-YYYYMMDD.dump` |

## Scheduled jobs (moved from GitHub Actions / cron-job.org, Dec 2026)

The alert, warm-up and digest jobs that cron-job.org used to trigger on GitHub now run on this
VM as systemd timers (all times India time). They use their own copy of the code in
`/opt/nse-jobs` (own Python environment), so the relay and the database are never touched,
and read secrets from `/etc/nse-price-relay.env`. Big scans take turns (a lock), so they never
pile up on the VM's memory. The scripts keep their own checks (market hours, trading day,
once-a-day sending), so a run on a holiday just logs "nothing to do".

| Timer | When (IST) | Same as GitHub workflow |
|---|---|---|
| `nse-job-update` | 08:25 daily | pulls the latest `main` (reinstalls packages if `requirements.txt` changed) |
| `nse-job-preopen` | 08:40 Mon-Fri | `warm-preopen-scan.yml` (Top Picks, Morning Digest, results calls, Tomorrow's Watchlist) |
| `nse-job-market-alerts` | every 15 min 09:00-15:45 Mon-Fri | `market-alerts.yml` |
| `nse-job-filings` | hourly at :30, 09:30-15:30 Mon-Fri | new NSE filings for holdings + watchlist to Telegram and the Filings tab, then reads their PDFs (`--mode=filings`, `filings-enrich`) |
| `nse-job-top-picks` | every 15 min 09:15-15:15 Mon-Fri | `warm-top-picks.yml`; its 15:15 run first runs `scripts/lab_close_pick.py` (the lab's strong-close book: picks from live prices, orders fill at the day's close in the 16:20 lab run, sold at the next open; it skips the day if it cannot run between 15:05 and 15:28). Check: `sudo journalctl -u nse-job@top-picks --since "15:10" \| grep lab_close_pick` |
| `nse-job-intraday-watchlist` | 09:20 Mon-Fri | `market-digest.yml` mode intraday-watchlist |
| `nse-job-tomorrow-watchlist` | 15:50 Mon-Fri | `warm_tomorrow_watchlist.yml` (plus end-of-day checks and portfolio) |
| `nse-job-lab-daily` | 16:20 Mon-Fri | none (VM only): `scripts/lab_daily.py`, the lab app's run in lab-only storage (scans ~1,050 stocks and saves the scan for the lab pages, runs the ghost-trading books (fills/exits, next-open orders, equity after charges and tax), lab ledger calls + returns) |
| `nse-job-lab-fundamentals` | Saturday 06:00 | none (VM only): `scripts/lab_fundamentals.py`, a few company numbers per lab stock from Screener.in (one page every 3 s, about an hour) for the lab books |
| `nse-job-day-report` | 19:00 Mon-Fri | none (VM only): first the main app's evening grading (FII/DII + `tools/backfill_ledger.py`, as `refresh-eod-data.yml`), then the evening news and results reader (`--mode=news-evening`: rates the day's results, filings and headlines for holdings, watchlist and stocks scored 65+ as good / routine / bad, one Telegram digest, "Good news tonight" badge on Tomorrow's Watchlist, head-start tracking on the Filings tab; uses the Claude CLI login below if present, else rules only), then the day report, which includes Main vs Lab (`tools/main_vs_lab.py`). The report, analysis and memory files (and the Sunday review) are also copied into the database (`scripts/save_report_copy.py`, keys `vm_report:*`), so the nightly off-VM database backup covers them. Run the reader alone with `sudo systemctl start nse-job@news-evening` |
| `nse-job-price-store` | 18:30 Mon-Fri | `warm_price_store.yml` |
| `nse-job-eod-refresh` (optional extra) | 20:15 and 22:15 Mon-Fri | `refresh-eod-data.yml` (FII/DII cash flows, then `tools/backfill_ledger.py`: the 1/5/20-day returns of the main app's past calls). GitHub's copy stays as a backup; running both is harmless (each run only fills what is still empty) |
| `nse-job-weekly-digest` | Sunday 09:00 | `market-digest.yml` mode weekly-digest |

### The main app's evening grading (Dec 2026): no manual step needed

GitHub ran the main app's evening grading hours late (the 15 Dec run fired 17 hours late), so
the nightly Main vs Lab comparison used stale numbers. It now runs as the first step of
`nse-job-day-report` (19:00 Mon-Fri, already installed; the VM fetches new code at 08:25):
FII/DII cash flows, then `tools/backfill_ledger.py`. Stock and Nifty returns are filled that
evening; the average-stock returns need the 19:45 NSE downloads, so the newest day's fill on the
next evening's run (or by GitHub's 22:00 backup run). Check it with
`sudo journalctl -u nse-job@day-report -n 80 | grep "forward returns"`.

Optional, not needed: `nse-job-eod-refresh.timer` adds runs at 20:15 and 22:15 (so average-stock
returns fill the same evening). It switches on only if `install_jobs.sh` is run again on the VM;
nothing breaks without it.

If a job fails you get one Telegram line: "VM job <name> failed at <time>".

Install or update (after this is on `main`):

```bash
REF=<commit-sha>   # pin a reviewed commit, not main
curl -fsSLo install_jobs.sh https://raw.githubusercontent.com/mrinaljhunjhunwala-ui/nse-smart-investor/$REF/deploy/oracle-relay/install_jobs.sh
less install_jobs.sh     # read it before running as root
sudo bash install_jobs.sh
```

The timers only switch on with `sudo ENABLE_TIMERS=1 bash .../install_jobs.sh`, and only when
`DATABASE_URL`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` and `UPSTOX_ANALYTICS_TOKEN` are filled in
`/etc/nse-price-relay.env` (optional: `ALERT_GMAIL_ADDRESS`, `ALERT_GMAIL_APP_PASSWORD`,
`ALERT_GMAIL_TO`, `ANGEL_HIST_API_KEY`, `ALERT_HOLDINGS=1`). **Switch the matching cron-job.org jobs
off at the same time**, or every message goes out twice.

| What | Command |
|---|---|
| Next run times | `systemctl list-timers 'nse-job-*'` |
| Run one now | `sudo systemctl start nse-job@top-picks` (any name from the table) |
| Its log | `sudo journalctl -u nse-job@top-picks -n 80` |
| Stop one | `sudo systemctl disable --now nse-job-top-picks.timer` |

**Fall back to GitHub:** the workflows still have their "Run workflow" button. Switch the VM timer
off (`sudo systemctl disable --now nse-job-<name>.timer`) and switch the matching cron-job.org
job back on (or add a `schedule:` block to the workflow).

## Staying up on Always Free

Oracle may stop an Always Free VM that looks idle for a week (CPU, network and memory all under
20%). `nse-keepbusy.timer` (installed by setup.sh) runs a lowest-priority CPU loop for 20 minutes
each hour between 00:00 and 08:59 IST so the VM never looks idle; it never slows the relay or
the database. If the VM still goes down, the GitHub workflow **Database health** checks the
database every hour and sends a Telegram message (and another when it is back).

## Costs and limits

- Oracle: the A1 / E2.1.Micro VM and one reserved IP are Always Free.
- Database (Neon free plan, 5 GB transfer a month): the relay writes one small document
  (~10 KB for ~110 stocks, ~24 KB at the 250-stock cap) every 20 s, about 12–28 MB per market
  day, plus the app's reads (at most one read per 10 s while a live page is open). That is well
  under 1 GB a month in normal use. To use less, set `RELAY_INTERVAL_S=30` in the secrets file
  and restart.
- The relay keeps the database awake during market hours (about 6½ hours a day), which uses
  some of Neon's free monthly compute time.

## Which stocks it relays

Up to 250, in this order: My Portfolio holdings, your watchlist, open paper trades, today's
Morning Digest picks, today's BUY calls and intraday levels, Nifty 50 / Nifty Bank / India VIX,
Top Picks, Tomorrow's Watchlist, then the rest of the NIFTY 50. The list is re-read every
5 minutes (the two big scan snapshots every 30 minutes). Anything else the app prices
still comes from Yahoo.
