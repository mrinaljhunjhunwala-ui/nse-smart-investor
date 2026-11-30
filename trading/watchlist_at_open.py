"""trading/watchlist_at_open.py — paper orders from Tomorrow's Watchlist fill at the next open.

The watchlist is built after the close. A real order placed then only fills at the next
session's open (on NSE the 09:15 price set by the pre-open call auction, which is the daily
bar's Open). So when the owner places a paper trade from the watchlist while the market is
closed, it becomes a pending order here instead of filling at the last close:
  1. queue_order: the order (account, qty, the pick's stop and target) waits in kv ORDERS_KEY.
  2. process_orders (watchlist warm-up runs and the Paper Trades page): once the next NSE
     session (weekends / holidays skipped) has a daily bar, it fills at that Open as a BUY,
     stamped 09:15. Opening at or below the stop, or at or above the target, it fills and exits
     at that same open. A stock that didn't trade that day lapses (a day order would have too).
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
LAPSE_AFTER_DAYS = 7           # no bar for the fill day this long after it → lapse

REASON_GAP_STOP = "Opened at or below the stop: bought at the open, sold straight away"
REASON_GAP_TARGET = "Opened at or above the target: bought at the open, sold straight away"


def _num(x) -> Optional[float]:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if v > 0 and v == v else None


def queue_order(ticker: str, ref_close: float, sl: float, tp: float, qty: int, account: str,
                reason: str = "", logged_date: Optional[_dt.date] = None) -> _dt.date:
    """Queue one owner order for the next open. Returns the session it fills on.

    logged_date: the session whose close the pick was priced off (default: the latest one,
    verdict_ledger.session_date). Placing the same stock again for the same account and
    session replaces the earlier order. Raises ValueError on unusable levels or a failed save."""
    from analysis.verdict_ledger import session_date
    ref, sl_v, tp_v = _num(ref_close), _num(sl), _num(tp)
    if not (ref and sl_v and tp_v and sl_v < ref < tp_v) or int(qty) < 1:
        raise ValueError(f"need stop < close < target and qty >= 1 (got {sl}/{ref_close}/{tp}, {qty})")
    ld = (logged_date or session_date()).isoformat()
    orders = [o for o in (_store.kv_get(ORDERS_KEY, [], user_id=KV_USER) or [])
              if (o.get("logged_date"), o.get("ticker"), o.get("account")) != (ld, ticker, account)]
    orders.append({"logged_date": ld, "ticker": ticker, "account": account, "qty": int(qty),
                   "ref_close": round(ref, 2), "sl": round(sl_v, 2), "tp": round(tp_v, 2),
                   "reason": reason})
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
    {"status": "filled", "fill_date", "fill_price", "exit_reason" (None unless it gapped past
    the stop or target, in which case it exits at the same open)}."""
    fill_day = fill_day_of(order["logged_date"])
    dates = _bar_dates(bars)
    on_day = dates[dates == fill_day]
    if len(on_day):
        o = _num(bars.iloc[int(on_day.index[0])]["Open"])
        if o is None:
            return {"status": "lapsed", "why": f"no opening price on {fill_day}"}
        o = round(o, 2)
        sl, tp = _num(order.get("sl")), _num(order.get("tp"))
        why = (REASON_GAP_STOP if sl and o <= sl else REASON_GAP_TARGET if tp and o >= tp else None)
        return {"status": "filled", "fill_date": fill_day, "fill_price": o, "exit_reason": why}
    if (dates > fill_day).any():
        return {"status": "lapsed", "why": f"did not trade on {fill_day}"}
    if (today - fill_day).days > LAPSE_AFTER_DAYS:
        return {"status": "lapsed", "why": f"no price data for {fill_day}"}
    return {"status": "pending"}


def _reason(order: dict) -> str:
    return (f"{order.get('reason') or 'Tomorrow Watch'} · bought at the open after the "
            f"{order['logged_date']} close (logged close ₹{order['ref_close']:,.2f}; plan stop "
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
            seen[acct] = (set() if done is None or done.empty else
                          {(str(t), str(ts)[:10]) for t, ts in zip(done["ticker"], done["timestamp"])})
        return seen[acct]

    keep = []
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
            continue
        acct, fill = o["account"], r["fill_price"]
        ts = f"{r['fill_date'].isoformat()}T{FILL_TIME}"
        try:
            if (o["ticker"], r["fill_date"].isoformat()) in _seen(acct):
                continue
            if r["exit_reason"]:
                # open_trade rejects a stop above the entry, so the plan is kept in the reason
                tid = _store.open_trade(o["ticker"], fill, int(o["qty"]), None, None,
                                        reason=_reason(o), account=acct, strategy=STRATEGY,
                                        timestamp=ts)
                _store.close_trade(tid, fill, r["exit_reason"], exit_time=ts)
                counts["gapped"] += 1
            else:
                _store.open_trade(o["ticker"], fill, int(o["qty"]), o["sl"], o["tp"],
                                  reason=_reason(o), account=acct, strategy=STRATEGY, timestamp=ts)
            counts["filled"] += 1
            _seen(acct).add((o["ticker"], r["fill_date"].isoformat()))
        except Exception as e:
            _log.warning("watchlist_at_open: %s fill failed, kept pending: %s", o["ticker"], e)
            keep.append(o)
    if len(keep) != len(orders) and not _store.kv_set(ORDERS_KEY, keep, user_id=KV_USER):
        _log.error("watchlist_at_open: order list not saved; next run skips the recorded fills")
    return counts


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
