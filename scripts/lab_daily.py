"""scripts/lab_daily.py — the lab app's daily run on the Oracle VM (nse-job-lab-daily.timer).

Nobody opens the lab app, so this does what its pages would, after the close, in lab-only
storage (lab_app.common.enable_lab_storage: Postgres schema ``lab`` / lab_trades.db). It runs
several ghost-trading books side by side (analysis/lab/books.py: each its own rules, ₹10 lakh
of paper money, own account and pending-order key). The main "Lab" account runs the 13 Dec 2026
face-off winner ("main"); its older quick-trade trades run out under their own rules ("control",
retired: no new buys), and that old rule goes on with fresh money as "quick":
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
     Study books (big-winner study: Cupid-type, Price doubled, Lab top 10 rising) buy only after
     the close of a month's first trading day, among Nifty 500 members, ranked on 2 years of
     prices; the monthly re-pick book also lists what to sell at the next open (kv
     ``lab_book_sells:<key>``). Their fade exit is checked on the week's last trading day.
     Face-off books (main) buy the same way, but after the close of every week's last trading day.
  e. each book's equity after charges (before tax), and the average Nifty 500 stock, for the
     Experiments page (analysis/lab/book_stats.py).
  f. a one-word review of each closed book trade (analysis/lab/review.py: right, wrong, sold
     too early, ...), kept in lab kv ``lab_reviews``.
  g. Tomorrow's Watchlist to Telegram, once a day (alerts/lab_watchlist.py).
  h. nothing on a non-trading day (IST). Re-running the same day is harmless.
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

ACCOUNT = B.MAIN.account   # "Lab": the main paper account (Paper Trades page)
STRATEGY = B.MAIN.strategy
ORDERS_KEY = B.MAIN.orders_key
KV_USER = "_system"
WATCH_SOURCE = "lab_tomorrow_watchlist"
_BUY = B.BUYS


CHECKED_KEY = "lab_book_checked:"   # + book key: {trade id: last day its stop and exits were checked}
SELLS_KEY = "lab_book_sells:"   # + book key: {"date", "sell": {ticker: why}} for the next open


def _fetch(ticker: str):
    from data.fetcher import fetch_single
    # 2y, not 1y: the score's 12-month strength term needs 253+ bars (a year is ~248)
    return fetch_single(ticker, period="2y", interval="1d")



def month_start(day: _dt.date) -> bool:
    """The month's first trading day: study books buy after its close."""
    from utils.nse_holidays import is_trading_day
    return is_trading_day(day) and not any(is_trading_day(day.replace(day=d)) for d in range(1, day.day))


def week_end(day: _dt.date) -> bool:
    """The week's last trading day: study books check their fade exit then."""
    from utils.nse_holidays import is_trading_day
    nxt = next((day + _dt.timedelta(days=i) for i in range(1, 11) if is_trading_day(day + _dt.timedelta(days=i))),
               day + _dt.timedelta(days=7))
    return nxt.isocalendar()[:2] != day.isocalendar()[:2]


def nifty500() -> set:
    try:
        from data.universe import get_universe
        return set(get_universe("nifty500"))
    except Exception:
        return set()


def study_features(tickers: list, fetch: Optional[Callable] = None) -> dict:
    """ticker -> {"rs_pct", "ret_252"} for the study books: strength rank among these Nifty 500 stocks
    (score100.cross_sectional_rs: 0.4 x 63-day + 0.3 x 126-day + 0.3 x 252-day return) and the 1-year
    price change in %. Uses 2 years of prices: a 252-day return needs 253+ bars."""
    from concurrent.futures import ThreadPoolExecutor

    from analysis.lab.score100 import cross_sectional_rs
    fetch = fetch or _fetch

    def one(t):
        try:
            df = fetch(t)
            return None if df is None or len(df) == 0 else df["Close"].dropna()
        except Exception:
            return None
    with ThreadPoolExecutor(max_workers=16) as ex:
        closes = {t: c for t, c in zip(tickers, ex.map(one, tickers)) if c is not None and len(c)}
    rs = cross_sectional_rs(closes)
    out = {}
    for t, c in closes.items():
        ret = (c.iloc[-1] / c.iloc[-253] - 1) * 100 if len(c) > 252 and c.iloc[-253] > 0 else None
        out[t] = {"rs_pct": round(rs[t], 1) if t in rs else None,
                  "ret_252": None if ret is None else round(float(ret), 1)}
    return out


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
    """This book's open trades as dicts."""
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


def fill_at_close(order: dict, bars, today: _dt.date) -> dict:
    """At-close book (scripts/lab_close_pick.py): the order fills at the official close of the day it was
    picked. Same result shape as trading.watchlist_at_open.fill_order."""
    import pandas as pd
    day = _dt.date.fromisoformat(order["logged_date"])
    bar = _bar_on(bars, day)
    if bar is not None and pd.notna(bar["Close"]) and float(bar["Close"]) > 0:
        return {"status": "filled", "fill_date": day, "fill_price": round(float(bar["Close"]), 2),
                "at_open": False, "exit_reason": None}
    later = bars is not None and any(pd.Timestamp(ix).date() > day for ix in bars.index)
    if later or (today - day).days > 3:
        return {"status": "lapsed", "why": f"no closing price on {day}"}
    return {"status": "pending"}


def _repick_sells(book, today, bars, store) -> int:
    """Monthly re-pick book: sell at today's open what the last signal day dropped."""
    due = store.kv_get(SELLS_KEY + book.key, None, user_id=KV_USER) or {}
    if not due.get("sell") or due.get("date", "") >= today.isoformat():
        return 0
    left, n = {}, 0
    for t in _book_open(store, book):
        why = due["sell"].get(t["ticker"])
        if not why:
            continue
        b = bars(t["ticker"])
        bar = _bar_on(b, today)
        if bar is None or _locked(b, today) == "down":   # no price or no buyers today: try again tomorrow
            left[t["ticker"]] = why
            continue
        o = round(float(bar["Open"]), 2)
        store.close_trade(int(t["id"]), o, f"Monthly re-pick: {why}, sold at the open ₹{o:,.2f}",
                          exit_time=f"{today.isoformat()}T09:15:00")
        n += 1
    store.kv_set(SELLS_KEY + book.key, dict(due, sell=left), user_id=KV_USER)
    return n


def _sessions_to_check(store, trade: dict, bars, last: Optional[str], today: _dt.date) -> list:
    """The days with a price bar this trade still has to be checked on, oldest first, `today` last when it
    has one. `last` = the last day checked (None: a new trade, so from the day it was bought)."""
    import pandas as pd
    entered = _dt.date.fromisoformat(str(trade["timestamp"])[:10])
    start = _dt.date.fromisoformat(last) if last else entered - _dt.timedelta(days=1)
    if str(trade["timestamp"])[11:16] > "09:15":   # bought during the day: that day's low came before the buy
        start = max(start, entered)
    days = [] if bars is None else sorted({pd.Timestamp(ix).date() for ix in bars.index})
    missed = [d for d in days if start < d < today]
    if missed:   # a stop set later was not there on earlier days
        moved = str(store.kv_get(store.levels_key(int(trade["id"]))) or "")[:10]
        missed = [d for d in missed if d.isoformat() > moved]
    return missed + [d for d in days if d == today and d > start]


def _exit_open(book, today, scores, bars, store, week_end_: bool, members: Optional[set]) -> int:
    """Check every open trade on each day since its last check, so a stop hit on a day this job did not run
    (or had no prices for) still sells, at that day's price. Returns how many were closed."""
    from trading import split_adjust
    seen = store.kv_get(CHECKED_KEY + book.key, None, user_id=KV_USER)
    first_run = seen is None   # nothing recorded yet: today only, past results stay as they are
    marks, closed = {}, 0
    for t in _book_open(store, book):
        tid, b = str(t["id"]), bars(t["ticker"])
        last = (seen or {}).get(tid)
        if first_run:
            last = (today - _dt.timedelta(days=1)).isoformat()
        for d in _sessions_to_check(store, t, b, last, today):
            last = d.isoformat()
            if _locked(b, d) == "down":   # no buyers at the lower limit: try again the next day
                continue
            live = d == today             # scores and the weekly check are only known for today
            hit = B.exit_on_bar(book, t, _bar_on(b, d), d, scores.get(t["ticker"]) if live else None,
                                _high_since(b, t, d) if book.trail_pct else None, week_end=week_end_ and live,
                                member=not live or not members or t["ticker"] in members)
            if not hit:
                continue
            if not split_adjust.blocks_exit(store, t, hit[0], today):
                store.close_trade(int(t["id"]), round(hit[0], 2), hit[1],
                                  exit_time=f"{d.isoformat()}T{'09:15' if book.at_close else '15:30'}:00")
                closed += 1
            break
        if last:
            marks[tid] = last
    store.kv_set(CHECKED_KEY + book.key, marks, user_id=KV_USER)
    return closed


def _manage_book(book, today, scores, bars, store, week_end_: bool = True, members: Optional[set] = None) -> dict:
    from trading.watchlist_at_open import fill_order
    from utils import kv
    counts = {"filled": 0, "closed": 0, "pending": 0, "lapsed": 0}
    if book.repick:
        counts["closed"] += _repick_sells(book, today, bars, store)
    orders = (store.kv_get(book.orders_key, [], user_id=KV_USER) or []) if book.orders_key else []
    keep = []
    for o in orders:
        try:
            r = (fill_at_close if book.at_close else fill_order)(o, bars(o["ticker"]), today)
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
        ts, px = f"{r['fill_date'].isoformat()}T{'15:30' if book.at_close else '09:15'}:00", r["fill_price"]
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
        done = [o for o in orders if o not in keep]   # only these: a pick ordered meanwhile stays
        kv.update(book.orders_key, lambda now: [o for o in now or [] if o not in done], user_id=KV_USER)

    counts["closed"] += _exit_open(book, today, scores, bars, store, week_end_, members)
    return counts


def fill_and_manage(today: _dt.date, scores: dict, history_fn: Callable, books=B.BOOKS,
                    week_end_: bool = True, members: Optional[set] = None) -> dict:
    """Per book: fill pending orders at today's open, then exit open trades on today's bar.
    week_end_ / members: the study books' weekly fade check and the Nifty 500 list."""
    import trade_store as store
    from trading import split_adjust
    held = store.fetch_open()
    if held is not None and not held.empty:
        done = split_adjust.sweep(store, held.to_dict("records"), today)
        if done:
            _log.info("split / bonus: open lab trades rescaled: %s", ", ".join(sorted(set(done))))
    cache: dict = {}

    def bars(t):
        if t not in cache:
            cache[t] = history_fn(t)
        return cache[t]
    out = {}
    for book in books:
        try:
            out[book.key] = _manage_book(book, today, scores, bars, store, week_end_, members)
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


def add_score3(rows: list, members: set) -> int:
    """The steady-rise score (13 Dec face-off 'third score'): each Nifty 500 member's smooth_trend as a
    percentile among the members scanned today, stored as row["score"]["score3"]. Only today's and
    earlier prices go in, so no look-ahead. Returns how many stocks got one."""
    from analysis.lab.score100 import steady_rise_scores
    ranks = steady_rise_scores({r["ticker"]: r.get("smooth") for r in rows if r["ticker"] in members})
    for r in rows:
        if r["ticker"] in ranks:
            r["score"]["score3"] = round(ranks[r["ticker"]], 1)
    return len(ranks)


def add_climb(rows: list, members: set) -> int:
    """The long-climb score (28 Dec 2026 picking test): each Nifty 500 member's climb_per_swing as a percentile
    among the members scanned today, stored as row["score"]["climb"]. Returns how many stocks got one."""
    from analysis.lab.score100 import percentile_scores
    ranks = percentile_scores({r["ticker"]: r.get("climb") for r in rows if r["ticker"] in members})
    for r in rows:
        if r["ticker"] in ranks:
            r["score"]["climb"] = round(ranks[r["ticker"]], 1)
    return len(ranks)


def add_blend(rows: list, main: dict) -> int:
    """The blend book's score (HIGH_BAR_2026-12): the main app's 0-90 score + the lab's 52-week part
    (0-20), stored as row["score"]["blend"] when both are known. Returns how many stocks got one."""
    n = 0
    for r in rows:
        hi = (r["score"].get("parts") or {}).get("high_tight")
        if r["ticker"] in main and hi is not None:
            r["score"]["blend"] = round(main[r["ticker"]] + float(hi), 1)
            n += 1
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
    if book.retired:
        return 0
    orders = store.kv_get(book.orders_key, [], user_id=KV_USER) or []
    all_open = store.fetch_open(book.account)
    held = set() if all_open is None or all_open.empty else set(all_open["ticker"])
    busy = held | {o["ticker"] for o in orders}
    mine = _book_open(store, book)
    ranked = [(r, rule) for r in sorted(rows, key=lambda r: B.rank(book, r), reverse=True)
              if (rule := B.entry_rule(book, r, fund.get(r["ticker"]), falling, today))]
    sells = {}
    if book.repick:   # keep what is still in the top max_open; sell the rest at the next open
        ranked = ranked[:book.max_open]
        want, scanned = {r["ticker"] for r, _ in ranked}, {r["ticker"] for r in rows}
        why = ("the market is falling (Nifty under its 200-day average)" if falling and book.rising_only
               else f"no longer among the top {book.max_open}")
        sells = {t["ticker"]: why for t in mine if t["ticker"] in scanned and t["ticker"] not in want}
        store.kv_set(SELLS_KEY + book.key, {"date": today.isoformat(), "sell": sells}, user_id=KV_USER)
    room = book.max_open - len(mine) + len(sells) - len(orders)
    cands = [(r, rule) for r, rule in ranked if r["ticker"] not in busy]
    n_new = min(max(0, room), len(cands))   # the study splits the cash over this many buys
    value = cash = None
    if book.pit and n_new:   # slot = book value / N, and never more than the cash left
        from analysis.lab import book_stats as bs
        trades, prices = _book_trades(store, book), {r["ticker"]: float(r["price"]) for r in rows}
        value = bs.equity(trades, prices)
        cash = (bs.cash(trades) + sum(prices.get(t["ticker"], 0.0) * int(t["quantity"]) for t in mine
                                      if t["ticker"] in sells)
                - sum(float(o["ref_close"]) * int(o["qty"]) for o in orders))
    placed = 0
    for r, rule in cands:
        if placed >= room:
            break
        f = fund.get(r["ticker"])
        if book.pit:
            plan = B.size(book, float(r["price"]), capital=value, cash=max(0.0, cash) / (n_new - placed))
        else:
            plan = B.size(book, float(r["price"]), atr14(history_fn(r["ticker"])) if book.stop_atr else None)
        if not plan:
            continue
        if cash is not None:
            cash -= plan["qty"] * float(r["price"])
        s = r["score"]
        orders.append({"ticker": r["ticker"], "logged_date": today.isoformat(), "ref_close": plan["ref_close"],
                       "qty": plan["qty"], "sl": plan.get("sl"), "tp": plan.get("tp"),
                       "reason": f"Auto: {book.name} (score {s.get('total')}, stage {s.get('stage')})",
                       "why": B.entry_why(book, r, rule, plan, f, falling, today)})
        busy.add(r["ticker"])
        placed += 1
    if placed and not store.kv_set(book.orders_key, orders, user_id=KV_USER):
        _log.error("lab book %s orders not saved", book.key)
        return 0
    return placed


def place_orders(rows: list, today: _dt.date, history_fn: Callable, falling: bool = False,
                 fund: Optional[dict] = None, books=B.BOOKS) -> dict:
    """Per book: next-open orders for the stocks its entry rule lets in. {book_key: placed}.
    Study books only get rows marked with n500 / study (run() does that on a month's first trading day)."""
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

    from trading import limit_orders
    step("waiting_orders", limit_orders.process)   # hand orders waiting for their price
    falling = market_falling(history_fn)
    out["market_falling"] = falling
    n500, signal = nifty500(), month_start(today)
    step("score3", add_score3, rows, n500)   # before the save: Top Picks shows it, the exits use it
    step("climb", add_climb, rows, n500)     # the long-climb book's entry and fade score
    step("blend", add_blend, rows, c.main_scores(today))   # the blend book's entry and fade score
    step("saved", c.save_scan, dict(scan, market_falling=falling), today)
    from alerts import lab_watchlist
    from analysis import verdict_ledger as vl
    step("telegram", lab_watchlist.send, rows, today, falling)   # Tomorrow's Watchlist, once a day
    step("trades", fill_and_manage, today, scores, history_fn, (*B.BOOKS, B.HAND), week_end(today), n500)
    step("returns", grade_all, vl)
    picks = [r for r in rows if r["score"].get("action") in _BUY][:20]   # what Top Picks shows
    step("calls", c.log_lab_calls, picks)
    step("watchlist", log_watchlist, rows)
    week = week_end(today)
    books = [b for b in B.BOOKS if not b.pit and not b.retired]
    if (signal or week) and rows and n500:   # study / face-off books: Nifty 500 members only
        rows = [dict(r, n500=r["ticker"] in n500) for r in rows]
        books += [b for b in B.BOOKS if b.weekly and week]
    if signal and rows and n500:   # study books: ranked on 2 years of prices
        step("study_features", lambda: study_features([r["ticker"] for r in rows if r["ticker"] in n500],
                                                      None if history_fn is _fetch else history_fn))
        feats = out["study_features"] if isinstance(out["study_features"], dict) else {}
        out["study_features"] = len(feats)
        rows = [dict(r, study=feats.get(r["ticker"])) for r in rows]
        books += [b for b in B.BOOKS if b.study]
    step("orders", place_orders, rows, today, history_fn, falling, load_fundamentals(), books)
    step("equity", record_equity, today, rows)
    step("review", review_trades, today, history_fn)   # after the exits and today's average-stock level
    return out


def grade_all(vl, max_passes: int = 20) -> dict:
    """Grade every due call, 200 at a time. One pass graded only the newest 200, and the
    ~385 watchlist rows a day left the 20 Top Picks ungraded (18 Dec 2026)."""
    attempted: set = set()
    total = {"passes": 0, "scanned": 0, "updated": 0}
    for _ in range(max_passes):
        s = vl.backfill_returns(attempted=attempted)
        if not s.get("scanned"):
            break
        total["passes"] += 1
        total["scanned"] += s["scanned"]
        total["updated"] += s.get("updated", 0)
        if not s.get("tickers_fetched"):   # prices down: stop, the next run retries
            break
    return total


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    print(run())
    return 0


if __name__ == "__main__":
    sys.exit(main())
