# NSE Lab — how to put it online (second app)

The Lab is a small, separate copy of the app that tries out the new 100-point
score. It has only six pages: Today, Top Picks, Tomorrow's Watchlist,
Verdict Calibration, Paper Trades and Experiments (the ghost-trading books). Your main app does not change.

## Steps (about 5 minutes)

1. Open https://share.streamlit.io and sign in the same way you do for the main app.
2. Click **Create app** → **Deploy a public app from GitHub**.
3. Fill in:
   - **Repository:** the same repo as the main app
   - **Branch:** `main`
   - **Main file path:** `lab_app/app.py`
   - **App URL:** pick a name, e.g. `nse-lab`
4. Click **Advanced settings** → **Secrets**. Open the main app's settings
   (its **⋮ → Settings → Secrets**), copy everything there, and paste it into
   the Lab's Secrets box. Leave out any Telegram keys if you don't want the Lab
   to be able to send messages (it doesn't send any today).
5. Click **Deploy**. The first start takes a few minutes.

You do **not** need to add `LAB_MODE`: the Lab switches it on by itself.

## What is kept apart

- The Lab's paper trades and its logged calls are saved in their own place:
  a separate `lab` section of the same database (or a `lab_trades.db` file if
  no database is set). The main app never reads or writes those, and the Lab
  never writes into the main app's records.
- The very first time, the Lab creates that empty `lab` section in your
  database. Nothing in the main app's tables is touched.

## If something looks wrong

- "Lab score not available yet" — the new scoring code isn't in `main` yet.
- "No price data right now" — the price source is down; try again later.
- To remove the Lab, delete the app in share.streamlit.io. The main app is unaffected.
