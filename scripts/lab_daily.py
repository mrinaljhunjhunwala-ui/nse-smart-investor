"""scripts/lab_daily.py — the lab app's daily run on the Oracle VM (nse-job-lab-daily.timer).

Nobody opens the lab app, so this does what its pages would, after the close, in lab-only
storage (lab_app.common.enable_lab_storage: Postgres schema ``lab`` / lab_trades.db):
  a. pending lab paper orders fill at today's open (trading.watchlist_at_open.fill_order;
     no limit, so they buy at the Open; an open past the stop / target exits there);
     open lab trades exit on today's bar at the stop, the target, after 20 sessions, or
     at the close when today's lab action is AVOID / SELL. A gap through the stop fills at the open.
  b. forward returns for past lab ledger calls (verdict_ledger.backfill_returns).
  c. live lab scan of niftytotalmarket (~1,050 stocks, 16 parallel fetches, a few minutes),
     saved to lab kv ``lab_scan_latest`` so the app pages show it without re-scanning
     -> today's calls (source lab_top_picks) and the watchlist buckets
     (source lab_tomorrow_watchlist, tag tw:<bucket>) in the lab ledger; the ledger
     dedups per day.
  d. next-open orders for today's STRONG BUY / BUY, best score first, up to MAX_OPEN
     trades held or pending. Risk 1% of ₹10,00,000 per trade, stop 2×ATR14, target 3×ATR14.
  e. nothing on a non-trading day (IST). Re-running the same day is harmless.
Every step is best-effort and logged; exit code is always 0 unless setup fails.
"""
from __future__ import annotations

import datetime as _dt
import logging
import os
import sys
from typing import Callable, Optional

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

_log = logging.getLogger("lab_daily")

ACCOUNT = "Lab"
STRATEGY = "Lab app auto"
ORDERS_KEY = "lab_auto_orders"
KV_USER = "_system"
CAPITAL = 1_000_000.0
RISK_PCT = 0.01
MAX_OPEN = 10
MAX_SESSIONS = 20
WATCH_SOURCE = "lab_tomorrow_watchlist"
_BUY = ("STRONG BUY", "BUY")


def _fetch(ticker: str):
    from data.fetcher import fetch_single
    return fetch_single(ticker, period="1y", interval="1d")


def _bar_on(bars, day: _dt.date):
    if bars is None or len(bars) == 0:
        return None
    import pandas as pd
    hit = [i for i, ix in enumerate(bars.index) if pd.Timestamp(ix).date() == day]
    return bars.iloc[hit[0]] if hit else None


def atr14(bars) -> Optional[float]:
    from utils.indicators import add_atr
    try:
        v = float(add_atr(bars.copy(), period=14)["ATR"].iloc[-1])
    except Exception:
        return None
    return v if v > 0 else None


def size_order(price: float, atr: float) -> Optional[dict]:
    """1% risk on a 2×ATR stop, at most a tenth of the capital in one trade."""
    stop, target = price - 2 * atr, price + 3 * atr
    if stop <= 0:
        return None
    qty = int(min(CAPITAL * RISK_PCT / (2 * atr), CAPITAL / MAX_OPEN / price))
    if qty < 1:
        return None
    return {"qty": qty, "sl": round(stop, 2), "tp": round(target, 2)}


def exit_on_bar(trade: dict, bar, today: _dt.date, action: Optional[str]):
    """(price, reason) to close `trade` on today's bar, or None to hold."""
    from analysis.verdict_ledger import horizon_target_date
    o, h, lo, c = (float(bar[k]) for k in ("Open", "High", "Low", "Close"))
    sl, tp = float(trade.get("sl") or 0), float(trade.get("tp") or 0)
    if sl and o <= sl:
        return o, "Gapped below the stop: sold at the open"
    if sl and lo <= sl:
        return sl, "Stop hit"
    if tp and o >= tp:
        return o, "Gapped above the target: sold at the open"
    if tp and h >= tp:
        return tp, "Target hit"
    entered = _dt.date.fromisoformat(str(trade["timestamp"])[:10])
    if horizon_target_date(entered, MAX_SESSIONS) <= today:
        return c, f"Time exit: {MAX_SESSIONS} sessions"
    if action in ("AVOID", "SELL"):
        return c, f"Lab action turned {action}: sold at the close"
    return None


def _auto_open(store):
    """This job's open trades as dicts (hand-made lab trades are left alone)."""
    df = store.fetch_open(ACCOUNT)
    if df is None or df.empty or "strategy" not in df.columns:
        return []
    return df[df["strategy"] == STRATEGY].to_dict("records")


def fill_and_manage(today: _dt.date, actions: dict, history_fn: Callable) -> dict:
    import trade_store as store
    from trading.watchlist_at_open import fill_order
    counts = {"filled": 0, "closed": 0, "pending": 0, "lapsed": 0}
    orders = store.kv_get(ORDERS_KEY, [], user_id=KV_USER) or []
    keep, bars_cache = [], {}

    def bars(t):
        if t not in bars_cache:
            bars_cache[t] = history_fn(t)
        return bars_cache[t]

    for o in orders:
        try:
            r = fill_order(o, bars(o["ticker"]), today)
        except Exception as e:
            _log.warning("lab order %s kept: %s", o.get("ticker"), e)
            keep.append(o)
            continue
        if r["status"] == "pending":
            keep.append(o)
            counts["pending"] += 1
            continue
        if r["status"] == "lapsed":
            _log.info("lab order %s lapsed: %s", o["ticker"], r["why"])
            counts["lapsed"] += 1
            continue
        ts = f"{r['fill_date'].isoformat()}T09:15:00"
        if r["exit_reason"]:   # opened past the stop / target: in and out at the open
            tid = store.open_trade(o["ticker"], r["fill_price"], int(o["qty"]), None, None,
                                   reason=o["reason"], account=ACCOUNT, strategy=STRATEGY, timestamp=ts)
            store.close_trade(tid, r["fill_price"], r["exit_reason"], exit_time=ts)
            counts["closed"] += 1
        else:
            store.open_trade(o["ticker"], r["fill_price"], int(o["qty"]), o["sl"], o["tp"],
                             reason=o["reason"], account=ACCOUNT, strategy=STRATEGY, timestamp=ts)
        counts["filled"] += 1
    if len(keep) != len(orders):
        store.kv_set(ORDERS_KEY, keep, user_id=KV_USER)

    for t in _auto_open(store):
        bar = _bar_on(bars(t["ticker"]), today)
        if bar is None:
            continue
        hit = exit_on_bar(t, bar, today, actions.get(t["ticker"]))
        if hit:
            store.close_trade(int(t["id"]), round(hit[0], 2), hit[1],
                              exit_time=f"{today.isoformat()}T15:30:00")
            counts["closed"] += 1
    return counts


def log_watchlist(rows: list) -> int:
    from types import SimpleNamespace

    from analysis import verdict_ledger as vl
    from lab_app.common import _LEDGER_VERDICT
    n = 0
    for r in rows:
        s = r["score"]
        verdict = _LEDGER_VERDICT.get(str(s.get("action")))
        for b in r.get("buckets") or []:
            if not verdict:
                break
            fv = SimpleNamespace(verdict=verdict, conviction=int(s.get("total") or 0), confidence=None,
                                 horizon="short", subsystem_labels={}, limiting_gate=None,
                                 primary_reason=f"{b['bucket']}: {b.get('reason', '')}")
            if vl.log_verdict(ticker=r["ticker"], final_verdict=fv, entry_price=r["price"],
                              composite_score=s.get("total"), signal_tags=[f"tw:{b['bucket']}"],
                              source=WATCH_SOURCE, horizon="short"):
                n += 1
                break   # one row per stock per day (the ledger key); first bucket wins
    return n


def market_falling(history_fn: Callable) -> bool:
    """Nifty below its 200-day average. In the replay buy signals barely worked then."""
    try:
        c = history_fn("^NSEI")["Close"].dropna()
        return len(c) >= 200 and float(c.iloc[-1]) < float(c.iloc[-200:].mean())
    except Exception as e:
        _log.warning("nifty 200-day check failed, treating market as rising: %s", e)
        return False


def place_orders(rows: list, today: _dt.date, history_fn: Callable, falling: bool = False) -> int:
    import trade_store as store
    orders = store.kv_get(ORDERS_KEY, [], user_id=KV_USER) or []
    all_open = store.fetch_open(ACCOUNT)
    held = set() if all_open is None or all_open.empty else set(all_open["ticker"])
    busy = held | {o["ticker"] for o in orders}
    room = MAX_OPEN - len(_auto_open(store)) - len(orders)
    placed = 0
    for r in sorted(rows, key=lambda r: r["score"].get("total") or 0, reverse=True):
        if room <= 0:
            break
        s = r["score"]
        if s.get("action") not in (("STRONG BUY",) if falling else _BUY) or r["ticker"] in busy:
            continue
        atr = atr14(history_fn(r["ticker"]))
        plan = size_order(float(r["price"]), atr) if atr else None
        if not plan:
            continue
        orders.append(dict(plan, ticker=r["ticker"], logged_date=today.isoformat(),
                           ref_close=round(float(r["price"]), 2),
                           reason=f"Auto: lab app pick (score {s.get('total')}, stage {s.get('stage')})"))
        busy.add(r["ticker"])
        room -= 1
        placed += 1
    if placed and not store.kv_set(ORDERS_KEY, orders, user_id=KV_USER):
        _log.error("lab orders not saved")
        return 0
    return placed


def run(today: Optional[_dt.date] = None, history_fn: Optional[Callable] = None,
        scan_fn: Optional[Callable] = None) -> dict:
    from lab_app import common as c
    from utils.nse_holidays import is_trading_day
    c.enable_lab_storage()
    today = today or c.today_ist()
    history_fn = history_fn or _fetch
    out: dict = {"date": today.isoformat()}
    if not is_trading_day(today):
        _log.info("lab_daily: %s is not a trading day, nothing to do", today)
        return dict(out, skipped=True)
    rows, scan, t0 = [], {}, _dt.datetime.now()
    try:
        scan = (scan_fn or c.live_scan)()   # live: the pages read what this run saves
        rows = scan.get("rows") or []
        if scan.get("error"):
            _log.warning("lab scan: %s", scan["error"])
    except Exception as e:
        _log.warning("lab scan failed: %s", e)
    out["scanned"] = len(rows)
    _log.info("lab_daily scan: %d stocks in %.0fs", len(rows), (_dt.datetime.now() - t0).total_seconds())
    actions = {r["ticker"]: r["score"].get("action") for r in rows}

    def step(name, fn, *a):
        try:
            out[name] = fn(*a)
        except Exception as e:
            _log.warning("lab_daily %s failed: %s: %s", name, type(e).__name__, e)
            out[name] = f"failed: {type(e).__name__}"
        _log.info("lab_daily %s: %s", name, out[name])

    step("saved", c.save_scan, scan, today)
    from analysis import verdict_ledger as vl
    step("trades", fill_and_manage, today, actions, history_fn)
    step("returns", vl.backfill_returns)
    picks = [r for r in rows if r["score"].get("action") in _BUY][:20]   # what Top Picks shows
    step("calls", c.log_lab_calls, picks)
    step("watchlist", log_watchlist, rows)
    falling = market_falling(history_fn)
    out["market_falling"] = falling
    step("orders", place_orders, rows, today, history_fn, falling)
    return out


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    print(run())
    return 0


if __name__ == "__main__":
    sys.exit(main())
