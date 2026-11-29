"""trading/watchlist_at_open.py — paper-trade Tomorrow's Watchlist picks the way a real order fills.

The watchlist logs each pick at the close (verdict_ledger, entry = that close). A real order
placed after the close only fills at the next session's open (on NSE the 09:15 price set by the
pre-open call auction, which is the daily bar's Open). This keeps a separate paper record that
does exactly that, so the gap between the logged close and the price you could actually get is
visible. The ledger, WATCHLIST_RULE and DECISION_RULE are untouched.

Flow (driven by scripts/warm_tomorrow_watchlist.py on every live run):
  1. queue_orders: each bullish pick (breakout, bullish reversal) becomes a pending order in kv
     key ORDERS_KEY with the pick's own stop and target. Bearish picks are skipped: a delivery
     (CNC) trade can't be held short overnight in India, and the Paper Trades page is long-only.
  2. process_orders: an order whose next NSE session (weekends / holidays skipped) has a daily
     bar fills at that bar's Open as a BUY in trade_store.WATCHLIST_OPEN_ACCOUNT, stamped 09:15.
     Opening at or below the stop, or at or above the target, it fills and exits at the open
     straight away. A stock that didn't trade that day lapses (a day order would have too).
  3. trade_utils.reconcile_paper_exits then closes later stop / target hits from daily bars.

Stops and targets stay at the levels the pick was logged with (as a bracket order would);
they are not re-anchored to the open. No Telegram: nothing here sends anything.
"""
from __future__ import annotations

import datetime as _dt
import logging
from typing import Callable, Optional

import pandas as pd

import trade_store as _store
from analysis.verdict_ledger import horizon_target_date

_log = logging.getLogger(__name__)

ACCOUNT = _store.WATCHLIST_OPEN_ACCOUNT
STRATEGY = "Tomorrow's Watchlist at next open"
ORDERS_KEY = "tw_open_orders"
KV_USER = "_system"
NOTIONAL = 10_000.0            # ₹ per paper trade; results are read in %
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


def bullish_picks(result: dict) -> list:
    """(pick, bucket) for the up-calls in a watchlist scan result (same split as the ledger tags)."""
    out = [(p, "breakout") for p in (result.get("breakout_candidates") or [])]
    out += [(p, "reversal_bull") for p in (result.get("reversal_watch") or [])
            if "Bearish" not in str(p.get("signal_type"))]
    return out


def queue_orders(result: dict, logged_date: _dt.date) -> int:
    """Add each bullish pick as a pending order for the next open. Returns how many were added.

    Once per (logged_date, ticker): the pre-open refresh re-logs the same session's picks.
    A pick without a clean stop < close < target is skipped (no bracket to place)."""
    orders = _store.kv_get(ORDERS_KEY, [], user_id=KV_USER) or []
    have = {(o.get("logged_date"), o.get("ticker")) for o in orders}
    added = 0
    for p, bucket in bullish_picks(result or {}):
        tk = str(p.get("ticker") or "")
        ref, sl, tp = _num(p.get("entry")), _num(p.get("sl")), _num(p.get("tp"))
        if not tk or (logged_date.isoformat(), tk) in have:
            continue
        if not (ref and sl and tp and sl < ref < tp):
            _log.info("watchlist_at_open: %s skipped, no usable stop/target (%s/%s/%s)", tk, sl, ref, tp)
            continue
        orders.append({"logged_date": logged_date.isoformat(), "ticker": tk, "bucket": bucket,
                       "ref_close": round(ref, 2), "sl": round(sl, 2), "tp": round(tp, 2),
                       "score": p.get("score")})
        have.add((logged_date.isoformat(), tk))
        added += 1
    if added and not _store.kv_set(ORDERS_KEY, orders, user_id=KV_USER):
        _log.error("watchlist_at_open: could not save %d new orders", added)
        return 0
    return added


def _bar_dates(bars: Optional[pd.DataFrame]) -> pd.Series:
    if bars is None or len(bars) == 0 or "Open" not in bars.columns:
        return pd.Series(dtype=object)
    return pd.Series([pd.Timestamp(i).date() for i in bars.index], index=range(len(bars)))


def fill_order(order: dict, bars: Optional[pd.DataFrame], today: _dt.date) -> dict:
    """Pure fill decision for one pending order.

    Returns {"status": "pending"} | {"status": "lapsed", "why"} |
    {"status": "filled", "fill_date", "fill_price", "exit_reason" (None unless it gapped past
    the stop or target, in which case it exits at the same open)}."""
    fill_day = horizon_target_date(_dt.date.fromisoformat(order["logged_date"]), 1)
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
    return (f"Tomorrow's Watchlist {order['logged_date']} ({order.get('bucket', 'pick')}): "
            f"logged at the close ₹{order['ref_close']:,.2f}; plan stop ₹{order['sl']:,.2f}, "
            f"target ₹{order['tp']:,.2f}")


def process_orders(today: Optional[_dt.date] = None,
                   history_fn: Optional[Callable] = None) -> dict:
    """Fill or lapse every pending order whose fill day has a bar. Never raises.

    Idempotent: a trade already recorded for (ticker, fill day) is not opened again, so a run
    that dies between writing the trade and saving the order list just tidies up next time."""
    counts = {"filled": 0, "gapped": 0, "lapsed": 0, "pending": 0}
    if history_fn is None:
        def history_fn(tk):
            from data.fetcher import fetch_single
            return fetch_single(tk, period="1mo", interval="1d")
    today = today or _dt.datetime.now(_dt.timezone(_dt.timedelta(hours=5, minutes=30))).date()
    try:
        orders = _store.kv_get(ORDERS_KEY, [], user_id=KV_USER) or []
        done = _store.load_by_account(ACCOUNT)
    except Exception as e:
        _log.warning("watchlist_at_open: orders unreadable: %s", e)
        return counts
    if not orders:
        return counts
    seen = set()
    if done is not None and not done.empty:
        seen = {(str(t), str(ts)[:10]) for t, ts in zip(done["ticker"], done["timestamp"])}

    keep = []
    for o in orders:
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
        fill, ts = r["fill_price"], f"{r['fill_date'].isoformat()}T{FILL_TIME}"
        if (o["ticker"], r["fill_date"].isoformat()) in seen:
            continue
        try:
            qty = max(1, int(NOTIONAL // fill))
            if r["exit_reason"]:
                # open_trade rejects a stop above the entry, so record the plan in the reason
                tid = _store.open_trade(o["ticker"], fill, qty, None, None, reason=_reason(o),
                                        account=ACCOUNT, strategy=STRATEGY, timestamp=ts)
                _store.close_trade(tid, fill, r["exit_reason"], exit_time=ts)
                counts["gapped"] += 1
            else:
                _store.open_trade(o["ticker"], fill, qty, o["sl"], o["tp"], reason=_reason(o),
                                  account=ACCOUNT, strategy=STRATEGY, timestamp=ts)
            counts["filled"] += 1
            seen.add((o["ticker"], r["fill_date"].isoformat()))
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
    """One row per filled trade: the close the watchlist logged (ledger entry) vs the open fill.

    gap_pct   = fill / close − 1, in %: positive means the open cost more than the logged close.
    ret_open  = realised result from the fill (closed trades), %.
    ret_close = the same exit measured from the logged close, %, i.e. what a close-based
                record would have shown for this trade."""
    cols = ["ticker", "logged_date", "fill_date", "ref_close", "fill", "gap_pct", "status",
            "exit_price", "exit_reason", "ret_open", "ret_close"]
    if trades is None or trades.empty:
        return pd.DataFrame(columns=cols)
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
            "ticker": t.get("ticker"), "logged_date": ld, "fill_date": fd, "ref_close": rc,
            "fill": fill, "gap_pct": (fill / rc - 1) * 100 if fill and rc else None,
            "status": t.get("status"), "exit_price": ex, "exit_reason": t.get("exit_reason"),
            "ret_open": (ex / fill - 1) * 100 if ex and fill else None,
            "ret_close": (ex / rc - 1) * 100 if ex and rc else None,
        })
    return pd.DataFrame(rows, columns=cols).sort_values(["fill_date", "ticker"], ascending=[False, True])


def gap_stats(table: pd.DataFrame) -> dict:
    """Headline numbers for gap_table: how much the logged close flatters the record."""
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
