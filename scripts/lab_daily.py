"""scripts/lab_daily.py — the lab app's daily run on the Oracle VM (nse-job-lab-daily.timer).

Nobody opens the lab app, so this does what its pages would, after the close, in lab-only
storage (lab_app.common.enable_lab_storage: Postgres schema ``lab`` / lab_trades.db). It runs
several ghost-trading books side by side (analysis/lab/books.py: each its own rules, ₹10 lakh
of paper money, own account and pending-order key; "Control" is the original "Lab" account):
  a. per book, pending paper orders fill at today's open (trading.watchlist_at_open.fill_order;
     no limit, so they buy at the Open). Open trades exit on today's bar by the book's rules
     (stop, target, trailing stop, time, score fade, stage 4, lab action). A gap through the
     stop fills at the open. A stock stuck at its price limit all day (High == Low) cannot be
     bought when it is up or sold when it is down: the order lapses / the exit waits a day.
  b. forward returns for past lab ledger calls (verdict_ledger.backfill_returns).
  c. live lab scan of niftytotalmarket (~1,050 stocks, 16 parallel fetches, a few minutes),
     saved to lab kv ``lab_scan_latest`` so the app pages show it without re-scanning
     -> today's calls (source lab_top_picks) and the watchlist buckets
     (source lab_tomorrow_watchlist, tag tw:<bucket>) in the lab ledger; the ledger
     dedups per day.
  d. per book, next-open orders for the stocks its entry rule lets in, best first, up to its
     max open trades. Each order carries the full reason (rule, score parts, company numbers
     from the weekly cache, market state, sizing maths); the trade keeps it in its reason.
  e. each book's equity after charges (before tax), and the average Nifty 500 stock, for the
     Experiments page (analysis/lab/book_stats.py).
  f. a one-word review of each closed book trade (analysis/lab/review.py: right, wrong, sold
     too early, ...), kept in lab kv ``lab_reviews``.
  g. nothing on a non-trading day (IST). Re-running the same day is harmless.
Every step is best-effort and logged; exit code is always 0 unless setup fails.
"""
from __future__ import annotations

import datetime as _dt
import json
import logging
import os
import sys
from typing import Callable, Optional

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from analysis.lab import books as B  # noqa: E402

_log = logging.getLogger("lab_daily")

ACCOUNT = B.CONTROL.account
STRATEGY = B.CONTROL.strategy
ORDERS_KEY = B.CONTROL.orders_key
KV_USER = "_system"
WATCH_SOURCE = "lab_tomorrow_watchlist"
_BUY = B.BUYS


def _fetch(ticker: str):
    from data.fetcher import fetch_single
    # 2y, not 1y: the score's 12-month strength term needs 253+ bars (a year is ~248)
    return fetch_single(ticker, period="2y", interval="1d")


def _bar_on(bars, day: _dt.date):
    if bars is None or len(bars) == 0:
        return None
    import pandas as pd
    hit = [i for i, ix in enumerate(bars.index) if pd.Timestamp(ix).date() == day]
    return bars.iloc[hit[0]] if hit else None


def _locked(bars, day: _dt.date) -> Optional[str]:
    """"up" / "down" when the stock traded at one price all day (High == Low) above / below the
    previous close: stuck at its price limit (circuit), so nobody could buy ("up") or sell ("down")."""
    import pandas as pd
    if bars is None or len(bars) < 2:
        return None
    hit = [i for i, ix in enumerate(bars.index) if pd.Timestamp(ix).date() == day]
    if not hit or hit[0] == 0:
        return None
    bar, prev = bars.iloc[hit[0]], float(bars["Close"].iloc[hit[0] - 1])
    if float(bar["High"]) != float(bar["Low"]):
        return None
    c = float(bar["Close"])
    return "up" if c > prev else "down" if c < prev else None


def _high_since(bars, trade: dict, day: _dt.date) -> Optional[float]:
    """Highest close from the entry day up to yesterday (for a trailing stop)."""
    import pandas as pd
    if bars is None or len(bars) == 0:
        return None
    entered = _dt.date.fromisoformat(str(trade["timestamp"])[:10])
    d = pd.Series([pd.Timestamp(i).date() for i in bars.index], index=bars.index)
    c = bars["Close"][(d >= entered) & (d < day)].dropna()
    return float(c.max()) if len(c) else None


def atr14(bars) -> Optional[float]:
    from utils.indicators import add_atr
    try:
        v = float(add_atr(bars.copy(), period=14)["ATR"].iloc[-1])
    except Exception:
        return None
    return v if v > 0 else None


def _book_open(store, book) -> list:
    """This book's open auto trades as dicts (hand-made lab trades are left alone)."""
    df = store.fetch_open(book.account)
    if df is None or df.empty or "strategy" not in df.columns:
        return []
    return df[df["strategy"] == book.strategy].to_dict("records")


def _book_trades(store, book):
    df = store.load_by_account(book.account)
    return df if df is None or df.empty else df[df["strategy"] == book.strategy]


def _reason(o: dict, fill: dict, sl, tp) -> str:
    """The order's reason record plus how it filled, as the trade's reason ("Auto: {json}")."""
    why = o.get("why")
    if not why:   # an order from before the books existed
        return o.get("reason") or "Auto"
    why = dict(why, filled={"date": fill["fill_date"].isoformat(), "price": fill["fill_price"]},
               sizing=dict(why.get("sizing") or {}, sl=sl, tp=tp))
    return "Auto: " + json.dumps(why, separators=(",", ":"), default=str)


def _manage_book(book, today, scores, bars, store) -> dict:
    from trading.watchlist_at_open import fill_order
    counts = {"filled": 0, "closed": 0, "pending": 0, "lapsed": 0}
    orders = store.kv_get(book.orders_key, [], user_id=KV_USER) or []
    keep = []
    for o in orders:
        try:
            r = fill_order(o, bars(o["ticker"]), today)
        except Exception as e:
            _log.warning("%s order %s kept: %s", book.key, o.get("ticker"), e)
            keep.append(o)
            continue
        if r["status"] == "pending":
            keep.append(o)
            counts["pending"] += 1
            continue
        if r["status"] == "filled" and _locked(bars(o["ticker"]), r["fill_date"]) == "up":
            r = {"status": "lapsed", "why": "stuck at its upper price limit all day, a real buy would not fill"}
        if r["status"] == "lapsed":
            _log.info("%s order %s lapsed: %s", book.key, o["ticker"], r["why"])
            counts["lapsed"] += 1
            continue
        ts, px = f"{r['fill_date'].isoformat()}T09:15:00", r["fill_price"]
        sl, tp = B.levels(book, px, o)
        kw = dict(reason=_reason(o, r, sl, tp), account=book.account, strategy=book.strategy, timestamp=ts)
        if r["exit_reason"]:   # opened past the stop / target: in and out at the open
            tid = store.open_trade(o["ticker"], px, int(o["qty"]), None, None, **kw)
            store.close_trade(tid, px, r["exit_reason"], exit_time=ts)
            counts["closed"] += 1
        else:
            store.open_trade(o["ticker"], px, int(o["qty"]), sl, tp, **kw)
        counts["filled"] += 1
    if len(keep) != len(orders):
        store.kv_set(book.orders_key, keep, user_id=KV_USER)

    for t in _book_open(store, book):
        b = bars(t["ticker"])
        bar = _bar_on(b, today)
        if bar is None or _locked(b, today) == "down":   # no buyers at the lower limit: try again tomorrow
            continue
        hit = B.exit_on_bar(book, t, bar, today, scores.get(t["ticker"]),
                            _high_since(b, t, today) if book.trail_pct else None)
        if hit:
            store.close_trade(int(t["id"]), round(hit[0], 2), hit[1], exit_time=f"{today.isoformat()}T15:30:00")
            counts["closed"] += 1
    return counts


def fill_and_manage(today: _dt.date, scores: dict, history_fn: Callable, books=B.BOOKS) -> dict:
    """Per book: fill pending orders at today's open, then exit open trades on today's bar."""
    import trade_store as store
    cache: dict = {}

    def bars(t):
        if t not in cache:
            cache[t] = history_fn(t)
        return cache[t]
    out = {}
    for book in books:
        try:
            out[book.key] = _manage_book(book, today, scores, bars, store)
        except Exception as e:   # one broken book must not stop the others
            _log.warning("lab book %s trades failed: %s: %s", book.key, type(e).__name__, e)
            out[book.key] = f"failed: {type(e).__name__}"
    return out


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


def load_fundamentals() -> dict:
    """ticker -> company numbers from the weekly job (scripts/lab_fundamentals.py); {} if none yet."""
    import trade_store as store
    from analysis.lab.fundamentals import FUND_KEY
    return (store.kv_get(FUND_KEY, {}, user_id=KV_USER) or {}).get("rows") or {}


def _place_book(book, rows, today, history_fn, falling, fund, store) -> int:
    orders = store.kv_get(book.orders_key, [], user_id=KV_USER) or []
    all_open = store.fetch_open(book.account)
    held = set() if all_open is None or all_open.empty else set(all_open["ticker"])
    busy = held | {o["ticker"] for o in orders}
    room = book.max_open - len(_book_open(store, book)) - len(orders)
    placed = 0
    for r in sorted(rows, key=lambda r: B.rank(book, r), reverse=True):
        if room <= 0:
            break
        if r["ticker"] in busy:
            continue
        f = fund.get(r["ticker"])
        rule = B.entry_rule(book, r, f, falling)
        if not rule:
            continue
        plan = B.size(book, float(r["price"]), atr14(history_fn(r["ticker"])) if book.stop_atr else None)
        if not plan:
            continue
        s = r["score"]
        orders.append({"ticker": r["ticker"], "logged_date": today.isoformat(), "ref_close": plan["ref_close"],
                       "qty": plan["qty"], "sl": plan.get("sl"), "tp": plan.get("tp"),
                       "reason": f"Auto: {book.name} (score {s.get('total')}, stage {s.get('stage')})",
                       "why": B.entry_why(book, r, rule, plan, f, falling, today)})
        busy.add(r["ticker"])
        room -= 1
        placed += 1
    if placed and not store.kv_set(book.orders_key, orders, user_id=KV_USER):
        _log.error("lab book %s orders not saved", book.key)
        return 0
    return placed


def place_orders(rows: list, today: _dt.date, history_fn: Callable, falling: bool = False,
                 fund: Optional[dict] = None, books=B.BOOKS) -> dict:
    """Per book: next-open orders for the stocks its entry rule lets in. {book_key: placed}."""
    import trade_store as store
    out = {}
    for book in books:
        try:
            out[book.key] = _place_book(book, rows, today, history_fn, falling, fund or {}, store)
        except Exception as e:
            _log.warning("lab book %s orders failed: %s: %s", book.key, type(e).__name__, e)
            out[book.key] = f"failed: {type(e).__name__}"
    return out


def record_equity(today: _dt.date, rows: list, books=B.BOOKS) -> dict:
    """Each book's equity after charges and tax at today's close, plus the average Nifty 500 stock."""
    import trade_store as store
    from analysis.lab import book_stats as bs
    prices = {r["ticker"]: float(r["price"]) for r in rows if r.get("price")}
    if not prices:   # no scan today: nothing to mark the books to
        return {}
    eq = {b.key: round(bs.equity(_book_trades(store, b), prices), 2) for b in books}
    try:
        from data.universe import get_universe
        n500 = set(get_universe("nifty500"))
    except Exception:
        n500 = set()
    basket = {t: p for t, p in prices.items() if t in n500} or prices
    state = bs.avg_stock_step(store.kv_get(bs.AVG_KEY, None, user_id=KV_USER), basket, today)
    store.kv_set(bs.AVG_KEY, state, user_id=KV_USER, compact=True)
    daily = store.kv_get(bs.DAILY_KEY, {}, user_id=KV_USER) or {}
    daily[today.isoformat()] = {"books": eq, "avg_stock": state["level"]}
    store.kv_set(bs.DAILY_KEY, daily, user_id=KV_USER, compact=True)
    return eq


def review_trades(today: _dt.date, history_fn: Callable, books=B.BOOKS) -> dict:
    """Label closed book trades not yet reviewed (or still pending). {label: count} of this run."""
    import trade_store as store
    from analysis.lab import book_stats as bs
    from analysis.lab import explain, review
    reviews = store.kv_get(review.REVIEW_KEY, {}, user_id=KV_USER) or {}
    daily = store.kv_get(bs.DAILY_KEY, {}, user_id=KV_USER) or {}
    cache, counts = {}, {}
    for book in books:
        df = _book_trades(store, book)
        if df is None or df.empty:
            continue
        for t in df[df["status"] == "CLOSED"].to_dict("records"):
            key = str(t["id"])
            if reviews.get(key, {}).get("label") not in (None, review.PENDING):
                continue
            if t["ticker"] not in cache:
                cache[t["ticker"]] = history_fn(t["ticker"])
            rec = review.with_call(review.review(t, cache[t["ticker"]], daily), explain.parse_why(t["reason"]))
            reviews[key] = dict(rec, book=book.key, ticker=t["ticker"])
            counts[rec["label"]] = counts.get(rec["label"], 0) + 1
    if counts and not store.kv_set(review.REVIEW_KEY, reviews, user_id=KV_USER, compact=True):
        _log.error("lab reviews not saved")
    return counts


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
    scores = {r["ticker"]: r["score"] for r in rows}

    def step(name, fn, *a):
        try:
            out[name] = fn(*a)
        except Exception as e:
            _log.warning("lab_daily %s failed: %s: %s", name, type(e).__name__, e)
            out[name] = f"failed: {type(e).__name__}"
        _log.info("lab_daily %s: %s", name, out[name])

    falling = market_falling(history_fn)
    out["market_falling"] = falling
    step("saved", c.save_scan, dict(scan, market_falling=falling), today)
    from analysis import verdict_ledger as vl
    step("trades", fill_and_manage, today, scores, history_fn)
    step("returns", vl.backfill_returns)
    picks = [r for r in rows if r["score"].get("action") in _BUY][:20]   # what Top Picks shows
    step("calls", c.log_lab_calls, picks)
    step("watchlist", log_watchlist, rows)
    step("orders", place_orders, rows, today, history_fn, falling, load_fundamentals())
    step("equity", record_equity, today, rows)
    step("review", review_trades, today, history_fn)   # after the exits and today's average-stock level
    return out


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    print(run())
    return 0


if __name__ == "__main__":
    sys.exit(main())
