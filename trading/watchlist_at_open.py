"""trading/watchlist_at_open.py — paper orders from Tomorrow's Watchlist fill at the next open.

The watchlist is built after the close. A real order placed then only fills at the next
session's open (on NSE the 09:15 price set by the pre-open call auction, which is the daily
bar's Open). So when the owner places a paper trade from the watchlist while the market is
closed, it becomes a pending order here instead of filling at the last close:
  1. queue_order: the order (account, qty, the pick's stop and target) waits in kv ORDERS_KEY.
  2. process_orders (watchlist warm-up runs and the Paper Trades page): once the next NSE
     session (weekends / holidays skipped) has a daily bar, the order works as a DAY LIMIT order
     at its `limit` price (default: the logged close + 0.5%, the best rule in the Dec 2026 entry
     study, 635 picks / 20 sessions):
       - Open at or below the limit: bought at the Open, stamped 09:15. Opening at or below the
         stop, or at or above the target, it fills and exits at that same open.
       - Open above the limit but the day's Low reaches it: bought at the limit, stamped
         FILL_TIME_INTRADAY (the exact time is unknown from a daily bar).
       - Never reaches the limit, or didn't trade: not filled; kept in LAPSED_KEY so the owner
         sees it.
     An order without a limit (placed before limits existed) buys at the Open.
  3. trade_utils.reconcile_paper_exits closes later stop / target hits from daily bars.

Only orders the owner places are traded; every pick is already graded in the verdict ledger
(Verdict Calibration), which stays on the logged close. Stops and targets stay at the levels
the pick was logged with (as a bracket order would). Nothing here sends a message.
"""
from __future__ import annotations

import datetime as _dt
import logging
from typing import Callable, Optional

import pandas as pd

import trade_store as _store
from analysis.verdict_ledger import horizon_target_date

_log = logging.getLogger(__name__)

STRATEGY = "Tomorrow's Watchlist at next open"
ORDERS_KEY = "tw_open_orders"
KV_USER = "_system"
FILL_TIME = "09:15:00"
FILL_TIME_INTRADAY = "12:00:00"  # shortcut: a daily bar can't say when the limit was touched
LIMIT_BUFFER = 0.005             # default limit = logged close + 0.5%
LAPSED_KEY = "tw_open_orders_lapsed"
LAPSED_KEEP = 50
LAPSE_AFTER_DAYS = 7           # no bar for the fill day this long after it → lapse

REASON_GAP_STOP = "Opened at or below the stop: bought at the open, sold straight away"
REASON_GAP_TARGET = "Opened at or above the target: bought at the open, sold straight away"
REASON_LIMIT_STOP = ("Bought at the limit and the day's low reached the stop: "
                     "assumed stopped out the same day (worst case)")


def _num(x) -> Optional[float]:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if v > 0 and v == v else None


def default_limit(ref_close: float) -> float:
    return round(float(ref_close) * (1 + LIMIT_BUFFER), 2)


def queue_order(ticker: str, ref_close: float, sl: float, tp: float, qty: int, account: str,
                reason: str = "", logged_date: Optional[_dt.date] = None,
                limit: Optional[float] = None) -> _dt.date:
    """Queue one owner order for the next open. Returns the session it fills on.

    logged_date: the session whose close the pick was priced off (default: the latest one,
    verdict_ledger.session_date). Placing the same stock again for the same account and
    session replaces the earlier order. limit: the most to pay (default close + 0.5%); it must
    sit above the stop and below the target. Raises ValueError on unusable levels or a failed save."""
    from analysis.verdict_ledger import session_date
    ref, sl_v, tp_v = _num(ref_close), _num(sl), _num(tp)
    if not (ref and sl_v and tp_v and sl_v < ref < tp_v) or int(qty) < 1:
        raise ValueError(f"need stop < close < target and qty >= 1 (got {sl}/{ref_close}/{tp}, {qty})")
    lim = _num(limit) if limit is not None else default_limit(ref)
    if not (lim and sl_v < lim < tp_v):
        raise ValueError(f"limit {limit} must be above the stop {sl_v} and below the target {tp_v}")
    ld = (logged_date or session_date()).isoformat()
    orders = [o for o in (_store.kv_get(ORDERS_KEY, [], user_id=KV_USER) or [])
              if (o.get("logged_date"), o.get("ticker"), o.get("account")) != (ld, ticker, account)]
    orders.append({"logged_date": ld, "ticker": ticker, "account": account, "qty": int(qty),
                   "ref_close": round(ref, 2), "sl": round(sl_v, 2), "tp": round(tp_v, 2),
                   "limit": round(lim, 2), "reason": reason})
    if not _store.kv_set(ORDERS_KEY, orders, user_id=KV_USER):
        raise ValueError("order not saved (database unavailable)")
    return fill_day_of(ld)


def fill_day_of(logged_date) -> _dt.date:
    """The session an order logged on `logged_date` fills on (the next NSE session)."""
    return horizon_target_date(_dt.date.fromisoformat(str(logged_date)), 1)


def pending_orders(account: Optional[str] = None) -> list:
    """Owner orders still waiting for their open (all accounts, or one). Never raises."""
    try:
        orders = _store.kv_get(ORDERS_KEY, [], user_id=KV_USER) or []
    except Exception as e:
        _log.debug("watchlist_at_open: pending orders unreadable: %s", e)
        return []
    return [o for o in orders if o.get("account") and (account is None or o["account"] == account)]


def _bar_dates(bars: Optional[pd.DataFrame]) -> pd.Series:
    if bars is None or len(bars) == 0 or "Open" not in bars.columns:
        return pd.Series(dtype=object)
    return pd.Series([pd.Timestamp(i).date() for i in bars.index], index=range(len(bars)))


def fill_order(order: dict, bars: Optional[pd.DataFrame], today: _dt.date) -> dict:
    """Pure fill decision for one pending order.

    Returns {"status": "pending"} | {"status": "lapsed", "why"} |
    {"status": "filled", "fill_date", "fill_price", "at_open" (False = filled at the limit
    later in the day), "exit_reason" (None unless it opened past the stop or target, in which
    case it exits at the same open)}."""
    fill_day = fill_day_of(order["logged_date"])
    dates = _bar_dates(bars)
    on_day = dates[dates == fill_day]
    if len(on_day):
        bar = bars.iloc[int(on_day.index[0])]
        o, lo = _num(bar["Open"]), _num(bar.get("Low"))
        if o is None:
            return {"status": "lapsed", "why": f"no opening price on {fill_day}"}
        o, lim = round(o, 2), _num(order.get("limit"))
        if lim is not None and o > lim:
            if lo is not None and lo <= lim:
                sl = _num(order.get("sl"))
                stopped = bool(sl and lo <= sl)
                return {"status": "filled", "fill_date": fill_day, "fill_price": round(lim, 2),
                        "at_open": False, "exit_reason": REASON_LIMIT_STOP if stopped else None,
                        "exit_price": round(sl, 2) if stopped else None}
            return {"status": "lapsed", "why": f"opened at ₹{o:,.2f} and never came down to the "
                                               f"₹{lim:,.2f} limit on {fill_day}"}
        sl, tp = _num(order.get("sl")), _num(order.get("tp"))
        why = (REASON_GAP_STOP if sl and o <= sl else REASON_GAP_TARGET if tp and o >= tp else None)
        return {"status": "filled", "fill_date": fill_day, "fill_price": o, "at_open": True,
                "exit_reason": why}
    if (dates > fill_day).any():
        return {"status": "lapsed", "why": f"did not trade on {fill_day}"}
    if (today - fill_day).days > LAPSE_AFTER_DAYS:
        return {"status": "lapsed", "why": f"no price data for {fill_day}"}
    return {"status": "pending"}


def _reason(order: dict) -> str:
    lim = f"; limit ₹{order['limit']:,.2f}" if order.get("limit") else ""
    return (f"{order.get('reason') or 'Tomorrow Watch'} · ordered after the "
            f"{order['logged_date']} close (logged close ₹{order['ref_close']:,.2f}{lim}; plan stop "
            f"₹{order['sl']:,.2f}, target ₹{order['tp']:,.2f})")


def process_orders(today: Optional[_dt.date] = None,
                   history_fn: Optional[Callable] = None) -> dict:
    """Fill or lapse every pending order whose fill day has a bar. Never raises.

    Idempotent: a trade already recorded for (account, ticker, fill day) is not opened again,
    so a run that dies between writing the trade and saving the order list tidies up next time."""
    counts = {"filled": 0, "gapped": 0, "lapsed": 0, "pending": 0}
    if history_fn is None:
        def history_fn(tk):
            from data.fetcher import fetch_single
            return fetch_single(tk, period="1mo", interval="1d")
    today = today or _dt.datetime.now(_dt.timezone(_dt.timedelta(hours=5, minutes=30))).date()
    try:
        orders = _store.kv_get(ORDERS_KEY, [], user_id=KV_USER) or []
    except Exception as e:
        _log.warning("watchlist_at_open: orders unreadable: %s", e)
        return counts
    if not orders:
        return counts
    seen: dict = {}

    def _seen(acct: str) -> set:
        if acct not in seen:
            done = _store.load_by_account(acct)
            if done is not None and not done.empty and "strategy" in done.columns:
                done = done[done["strategy"] == STRATEGY]   # a manual same-day trade is not this order
            seen[acct] = (set() if done is None or done.empty else
                          {(str(t), str(ts)[:10]) for t, ts in zip(done["ticker"], done["timestamp"])})
        return seen[acct]

    keep, lapsed = [], []
    for o in orders:
        if not o.get("account"):
            continue        # queued automatically by the first version (every pick): dropped
        try:
            r = fill_order(o, history_fn(o["ticker"]), today)
        except Exception as e:
            _log.warning("watchlist_at_open: %s kept pending: %s", o.get("ticker"), e)
            keep.append(o)
            continue
        if r["status"] == "pending":
            keep.append(o)
            counts["pending"] += 1
            continue
        if r["status"] == "lapsed":
            _log.info("watchlist_at_open: %s (%s) lapsed: %s", o["ticker"], o["logged_date"], r["why"])
            counts["lapsed"] += 1
            lapsed.append(dict(o, why=r["why"]))
            continue
        acct, fill = o["account"], r["fill_price"]
        ts = f"{r['fill_date'].isoformat()}T{FILL_TIME if r['at_open'] else FILL_TIME_INTRADAY}"
        try:
            if (o["ticker"], r["fill_date"].isoformat()) in _seen(acct):
                lapsed.append(dict(o, why=f"already recorded as a watchlist trade on {r['fill_date']}"))
                continue
            if r["exit_reason"]:
                # open_trade rejects a stop above the entry, so the plan is kept in the reason
                tid = _store.open_trade(o["ticker"], fill, int(o["qty"]), None, None,
                                        reason=_reason(o), account=acct, strategy=STRATEGY,
                                        timestamp=ts)
                _store.close_trade(tid, r.get("exit_price") or fill, r["exit_reason"], exit_time=ts)
                counts["gapped"] += 1
            else:
                _store.open_trade(o["ticker"], fill, int(o["qty"]), o["sl"], o["tp"],
                                  reason=_reason(o), account=acct, strategy=STRATEGY, timestamp=ts)
            counts["filled"] += 1
            _seen(acct).add((o["ticker"], r["fill_date"].isoformat()))
        except Exception as e:
            _log.warning("watchlist_at_open: %s fill failed, kept pending: %s", o["ticker"], e)
            keep.append(o)
    if lapsed:
        try:
            old = _store.kv_get(LAPSED_KEY, [], user_id=KV_USER) or []
            _store.kv_set(LAPSED_KEY, (old + lapsed)[-LAPSED_KEEP:], user_id=KV_USER)
        except Exception as e:
            _log.warning("watchlist_at_open: unfilled orders not recorded: %s", e)
    if len(keep) != len(orders) and not _store.kv_set(ORDERS_KEY, keep, user_id=KV_USER):
        _log.error("watchlist_at_open: order list not saved; next run skips the recorded fills")
    return counts


def lapsed_orders() -> list:
    """Recent orders that were not filled (limit never reached / didn't trade), newest last."""
    try:
        return _store.kv_get(LAPSED_KEY, [], user_id=KV_USER) or []
    except Exception as e:
        _log.debug("watchlist_at_open: unfilled orders unreadable: %s", e)
        return []


def logged_date_of(fill_date: _dt.date) -> _dt.date:
    """The watchlist session a fill belongs to: the NSE session before the fill day."""
    return horizon_target_date(fill_date, -1)


def gap_table(trades: Optional[pd.DataFrame], ledger: Optional[pd.DataFrame]) -> pd.DataFrame:
    """One row per open-filled trade (strategy STRATEGY): the close the watchlist logged
    (ledger entry) vs the open fill.

    gap_pct   = fill / close − 1, in %: positive means the open cost more than the logged close.
    ret_open  = realised result from the fill (closed trades), %.
    ret_close = the same exit measured from the logged close, %, i.e. what a close-based
                record would have shown for this trade."""
    cols = ["ticker", "account", "logged_date", "fill_date", "ref_close", "fill", "gap_pct",
            "status", "exit_price", "exit_reason", "ret_open", "ret_close"]
    if trades is None or trades.empty or "strategy" not in trades.columns:
        return pd.DataFrame(columns=cols)
    trades = trades[trades["strategy"] == STRATEGY]
    ref = {}
    if ledger is not None and not ledger.empty and {"logged_date", "ticker", "entry_price"} <= set(ledger.columns):
        ref = {(str(d)[:10], str(t)): _num(p)
               for d, t, p in zip(ledger["logged_date"], ledger["ticker"], ledger["entry_price"])}
    rows = []
    for t in trades.to_dict("records"):
        try:
            fd = pd.Timestamp(t["timestamp"]).date()
        except Exception:
            continue
        ld = logged_date_of(fd)
        fill, rc = _num(t.get("price")), ref.get((ld.isoformat(), str(t.get("ticker"))))
        ex = _num(t.get("exit_price")) if str(t.get("status")) == "CLOSED" else None
        rows.append({
            "ticker": t.get("ticker"), "account": t.get("account"), "logged_date": ld,
            "fill_date": fd, "ref_close": rc, "fill": fill,
            "gap_pct": (fill / rc - 1) * 100 if fill and rc else None,
            "status": t.get("status"), "exit_price": ex, "exit_reason": t.get("exit_reason"),
            "ret_open": (ex / fill - 1) * 100 if ex and fill else None,
            "ret_close": (ex / rc - 1) * 100 if ex and rc else None,
        })
    if not rows:
        return pd.DataFrame(columns=cols)
    return pd.DataFrame(rows, columns=cols).sort_values(["fill_date", "ticker"], ascending=[False, True])


def gap_stats(table: pd.DataFrame) -> dict:
    """Headline numbers for gap_table: how much the logged close flatters the result."""
    g = pd.to_numeric(table.get("gap_pct"), errors="coerce").dropna() if len(table) else pd.Series(dtype=float)
    closed = table[table["ret_open"].notna() & table["ret_close"].notna()] if len(table) else table
    return {
        "n_filled": int(len(table)),
        "n_gap_ref": int(len(g)),
        "mean_gap": float(g.mean()) if len(g) else None,
        "worse": int((g > 0).sum()),
        "n_closed": int(len(closed)),
        "mean_ret_open": float(closed["ret_open"].mean()) if len(closed) else None,
        "mean_ret_close": float(closed["ret_close"].mean()) if len(closed) else None,
        "gapped_out": int(table["exit_reason"].isin([REASON_GAP_STOP, REASON_GAP_TARGET]).sum())
        if len(table) else 0,
    }


def source_split(trades: pd.DataFrame, cur_prices: dict) -> dict:
    """Owner, 10 Dec 2026: score the app's own picks (STRATEGY) apart from hand-picked
    trades in one account. {"App picks"|"My picks": {n, closed, wins, avg_pct}}; avg_pct
    is the mean % return per trade, closed at exit price, open at ``cur_prices``
    (ticker -> price; an open trade without one is left out)."""
    out = {}
    if trades is None or trades.empty:
        return out
    app = trades.get("strategy", pd.Series("", index=trades.index)).astype(str) == STRATEGY
    for label, g in (("App picks", trades[app]), ("My picks", trades[~app])):
        rets, wins, closed = [], 0, 0
        for _, r in g.iterrows():
            ep = float(r.get("price") or 0)
            if ep <= 0:
                continue
            if str(r.get("status")) == "OPEN":
                px = cur_prices.get(str(r["ticker"]))
                if px is None:
                    continue
            else:
                px = float(r.get("exit_price") or 0) or None
                if px is None:
                    continue
                closed += 1
                wins += px > ep
            rets.append((float(px) - ep) / ep * 100)
        if len(g):
            out[label] = {"n": len(g), "closed": closed, "wins": int(wins),
                          "avg_pct": sum(rets) / len(rets) if rets else None}
    return out
