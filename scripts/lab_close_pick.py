"""scripts/lab_close_pick.py — the lab's strong-close book: pick from LIVE prices before the close.

Runs as the first step of the VM's top-picks job (deploy/oracle-relay/run_job.sh); that timer fires every
15 min, and this script does nothing except in its 15:15 run (window 15:05-15:28 IST on a trading day), so a
late or missed run skips the day instead of picking from the final close afterwards (no look-ahead).

Rule (NEXT_DAY_WATCHLIST_2026-12, rule c): a Nifty 500 stock up on the day, trading within the top 10% of the
day's range, on at least 1.5x its average volume of the last 20 sessions (from the lab scan saved by the
previous evening's lab_daily run). Volume so far at 15:15 is short of the full day, so the live test is a
little stricter than the replay. Strongest volume first, up to the book's 10 slots (about ₹1 lakh each).
Each pick becomes an order in the book's kv (filled at today's official close by scripts/lab_daily.py at 16:20,
sold at the next 09:15 open by the next evening's run) and a lab ledger call tagged tw:close, so Lab
Calibration grades it. A record of the run is kept in lab kv ``lab_close_pick_last``.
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

_log = logging.getLogger("lab_close_pick")
IST = _dt.timezone(_dt.timedelta(hours=5, minutes=30))
WINDOW = (_dt.time(15, 5), _dt.time(15, 28))   # the 15:15 timer run; past 15:28 the close is too near
TOP_FRACTION, VOL_X = 0.9, 1.5
LAST_KEY = "lab_close_pick_last"
KV_USER = "_system"
SOURCE = "lab_tomorrow_watchlist"   # the watchlist calls' ledger source; the tag tells the bucket


def pick(rows: list, quotes: dict, members: set) -> list:
    """Stocks passing the strong-close rule on live quotes, strongest volume first. Pure."""
    out = []
    for r in rows:
        t, v20 = r.get("ticker"), r.get("vol20")
        q = quotes.get(t) or {}
        if t not in members or not v20 or q.get("eod"):
            continue
        try:
            p, prev, hi, lo, vol = (float(q[k]) for k in ("price", "prev_close", "high", "low", "volume"))
        except (KeyError, TypeError, ValueError):
            continue
        if hi <= lo or not prev > 0 or not p > prev:
            continue
        place, vx = (p - lo) / (hi - lo), vol / float(v20)
        if place >= TOP_FRACTION and vx >= VOL_X:
            out.append({"ticker": t, "price": round(p, 2), "chg_pct": round((p / prev - 1) * 100, 2),
                        "place": round(place, 3), "vol_x": round(vx, 2), "row": r})
    return sorted(out, key=lambda x: x["vol_x"], reverse=True)


def _quotes(tickers: list) -> dict:
    from utils.live_price import get_live_prices_batch   # Upstox first, then the other tiers
    return {t: q for t, q in get_live_prices_batch(tickers, max_wait_seconds=90).items() if q}


def run(now: Optional[_dt.datetime] = None, quotes_fn: Optional[Callable] = None,
        members: Optional[set] = None) -> dict:
    now = (now or _dt.datetime.now(IST)).astimezone(IST)
    today = now.date()
    from utils.nse_holidays import is_trading_day, prev_trading_day
    if not is_trading_day(today):
        return {"date": today.isoformat(), "skipped": "not a trading day"}
    if not WINDOW[0] <= now.time() <= WINDOW[1]:
        return {"date": today.isoformat(), "skipped": f"outside {WINDOW[0]:%H:%M}-{WINDOW[1]:%H:%M} IST"}

    import trade_store as store
    from analysis.lab import books as B
    from lab_app import common as c
    c.enable_lab_storage()
    book = next(b for b in B.BOOKS if b.at_close)
    out = {"date": today.isoformat(), "time": now.strftime("%H:%M")}

    def done(**kw):
        out.update(kw)
        store.kv_set(LAST_KEY, out, user_id=KV_USER)
        _log.info("lab_close_pick: %s", out)
        return out
    scan = c.saved_scan()
    if not scan or scan.get("as_of") != prev_trading_day(today).isoformat():
        return done(skipped="no lab scan from the last trading day (20-day volumes unknown)")
    if members is None:
        from data.universe import get_universe
        members = set(get_universe("nifty500"))
    rows = [r for r in scan["rows"] if r.get("ticker") in members and r.get("vol20")]
    if not rows:   # the first day after this went live: the saved scan has no 20-day volumes yet
        return done(skipped="the saved lab scan has no 20-day volumes yet")
    quotes = (quotes_fn or _quotes)([r["ticker"] for r in rows])
    picks = pick(rows, quotes, members)
    orders = store.kv_get(book.orders_key, [], user_id=KV_USER) or []
    busy = {o["ticker"] for o in orders if o.get("logged_date") == today.isoformat()}   # a re-run adds nothing twice
    room = book.max_open - len(busy)   # yesterday's buys were sold at this morning's open
    placed = []
    for p in picks:
        if len(placed) >= room:
            break
        if p["ticker"] in busy:
            continue
        plan = B.size(book, p["price"])
        if not plan:
            continue
        rule = (f"strong close at {now:%H:%M}: ₹{p['price']:,.2f}, {p['chg_pct']:+.1f}% on the day, "
                f"{p['place'] * 100:.0f}% of the way up the day's range, volume {p['vol_x']:.1f}× its 20-day average")
        why = B.entry_why(book, p["row"], rule, plan, None, False, today)
        orders.append({"ticker": p["ticker"], "logged_date": today.isoformat(), "ref_close": plan["ref_close"],
                       "qty": plan["qty"], "sl": None, "tp": None, "fill": "close",
                       "reason": f"Auto: {book.name}", "why": why})
        placed.append(p["ticker"])
        _ledger(p, rule)
    if placed and not store.kv_set(book.orders_key, orders, user_id=KV_USER):
        return done(error="orders not saved", picked=placed)
    return done(quotes=len(quotes), passed=len(picks), picked=placed)


def _ledger(p: dict, rule: str) -> None:
    """A lab ledger call (tag tw:close) so Lab Calibration grades it. Best-effort."""
    from types import SimpleNamespace

    from analysis import verdict_ledger as vl
    s = p["row"].get("score") or {}
    fv = SimpleNamespace(verdict="BUY", conviction=int(s.get("total") or 0), confidence=None, horizon="short",
                         subsystem_labels={}, limiting_gate=None, primary_reason=f"close: {rule}")
    try:
        vl.log_verdict(ticker=p["ticker"], final_verdict=fv, entry_price=p["price"], composite_score=s.get("total"),
                       signal_tags=["tw:close"], source=SOURCE, horizon="short")
    except Exception as e:
        _log.warning("ledger %s: %s", p["ticker"], e)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    print("lab_close_pick:", run())
    return 0


if __name__ == "__main__":
    sys.exit(main())
