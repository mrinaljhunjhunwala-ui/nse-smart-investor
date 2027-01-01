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

Hold till fade (owner, 17 Dec 2026): orders that fill from NEW_RULE_FROM on ignore the pick's
stop and target. They get a stop 15% under the price paid, no target, and fade_exits sells them
on the rule that won the Dec 2026 score face-off ("current score, fade + 15% stop"): the 0-90
score below FADE_BELOW or a downtrend (Lab trend stage 4), checked on the week's last session,
and MAX_SESSIONS at most. App picks filled earlier keep their old plan and run out.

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
from utils import kv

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

NEW_RULE_FROM = _dt.date(2026, 12, 18)   # first fill day under hold-till-fade (approved 17 Dec)
STOP_PCT = 0.15
FADE_BELOW = 40.0
MAX_SESSIONS = 120
FADE_KEY = "tw_fade_checked"           # {"session": iso date, "ids": [trade ids checked that session]}
LABEL_OLD_RULE = "App picks, old rule (winding down)"
LABEL_NEW_RULE = "App picks (new rule from 17 Dec)"
HOLD_SHORT = f"Hold till the score falls below {FADE_BELOW:.0f}"   # table cell
HOLD_ALERT = (f"Hold while the score stays strong; sell if it falls below {FADE_BELOW:.0f} "
              f"or {STOP_PCT:.0%} below the buy price.")                  # one Telegram line
NEW_RULE_PLAN = (f"Hold while the score stays strong; sell if it falls below {FADE_BELOW:.0f} or the price "
                 f"falls {STOP_PCT:.0%} below the buy price. In past tests good picks were held about 3–4 months.")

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


def hold_stop(entry) -> float:
    """The hold-till-fade stop: STOP_PCT under the entry (0.0 when there is no entry)."""
    e = _num(entry)
    return round(e * (1 - STOP_PCT), 2) if e else 0.0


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
    if lim and sl_v:   # the fill is at most the limit, so this keeps the stop within MAX_BUY_STOP_PCT of it
        sl_v = _store.cap_buy_stop(lim, sl_v)
    if not (lim and sl_v < lim < tp_v):
        raise ValueError(f"limit {limit} must be above the stop {sl_v} and below the target {tp_v}")
    ld = (logged_date or session_date()).isoformat()
    order = {"logged_date": ld, "ticker": ticker, "account": account, "qty": int(qty),
             "ref_close": round(ref, 2), "sl": round(sl_v, 2), "tp": round(tp_v, 2),
             "limit": round(lim, 2), "reason": reason}

    def _add(now):
        return [o for o in now or []
                if (o.get("logged_date"), o.get("ticker"), o.get("account")) != (ld, ticker, account)] + [order]
    try:
        kv.update(ORDERS_KEY, _add, user_id=KV_USER)
    except Exception as e:
        raise ValueError("order not saved (database unavailable)") from e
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


def _reason(order: dict, new_rule: bool = False) -> str:
    lim = f"; limit ₹{order['limit']:,.2f}" if order.get("limit") else ""
    plan = (f"plan: stop {STOP_PCT:.0%} under the fill, sell when the score falls below {FADE_BELOW:.0f} "
            f"or the trend turns down" if new_rule else
            f"plan stop ₹{order['sl']:,.2f}, target ₹{order['tp']:,.2f}")
    return (f"{order.get('reason') or 'Tomorrow Watch'} · ordered after the "
            f"{order['logged_date']} close (logged close ₹{order['ref_close']:,.2f}{lim}; {plan})")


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
        new_rule = fill_day_of(o["logged_date"]) >= NEW_RULE_FROM
        try:
            # the new rule has no target, and its stop only exists once the fill price is known
            r = fill_order(dict(o, sl=None, tp=None) if new_rule else o, history_fn(o["ticker"]), today)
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
                                        reason=_reason(o, new_rule), account=acct, strategy=STRATEGY,
                                        timestamp=ts)
                _store.close_trade(tid, r.get("exit_price") or fill, r["exit_reason"], exit_time=ts)
                counts["gapped"] += 1
            else:
                sl, tp = (hold_stop(fill), None) if new_rule else (o["sl"], o["tp"])
                _store.open_trade(o["ticker"], fill, int(o["qty"]), sl, tp,
                                  reason=_reason(o, new_rule), account=acct, strategy=STRATEGY, timestamp=ts)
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
    done = [o for o in orders if o not in keep]
    if done:   # take out only these: the prices took a while and a new order may have come in
        try:
            kv.update(ORDERS_KEY, lambda now: [o for o in now or [] if o not in done], user_id=KV_USER)
        except Exception as e:
            _log.error("watchlist_at_open: order list not saved (%s); next run skips the recorded fills", e)
    return counts


def is_new_rule(trade) -> bool:
    """An App pick filled on or after NEW_RULE_FROM (hold till fade + 15% stop)."""
    if str(trade.get("strategy") or "") != STRATEGY:
        return False
    try:
        return pd.Timestamp(trade.get("timestamp")).date() >= NEW_RULE_FROM
    except Exception:
        return False


def _week_end(day: _dt.date) -> bool:
    """The week's last trading day (same test as scripts/lab_daily.week_end)."""
    from utils.nse_holidays import is_trading_day
    nxt = next((day + _dt.timedelta(days=i) for i in range(1, 11) if is_trading_day(day + _dt.timedelta(days=i))),
               day + _dt.timedelta(days=7))
    return nxt.isocalendar()[:2] != day.isocalendar()[:2]


def _live_score(ticker: str) -> Optional[float]:
    from analysis.score import score_stock
    s = score_stock(ticker)
    return float(s.score) if s.action not in ("DATA_UNAVAILABLE", "ERROR") and s.score > 0 else None


def fade_exits(now: Optional[_dt.datetime] = None, score_fn: Optional[Callable] = None,
               history_fn: Optional[Callable] = None) -> list:
    """Sell new-rule App picks the face-off rule says to sell, at the latest session's close.

    Runs only while the market is shut, so the latest daily bar is a finished session.
    On the week's last session: score (score_fn, the live 0-90 score) below FADE_BELOW, or the
    Lab trend stage is 4 (downtrend). Any session: MAX_SESSIONS held. No score = no sale
    (shortcut: the study also sold stocks that left the Nifty 500; not tracked live).
    The 15% stop sits on the trade itself and is caught by the normal stop checks.
    Each trade is checked once per session (FADE_KEY). Never raises."""
    from analysis.lab.score100 import _trend_stage
    from utils.nse_holidays import is_trading_day
    now = now or _dt.datetime.now(_dt.timezone(_dt.timedelta(hours=5, minutes=30)))
    if is_trading_day(now.date()) and _dt.time(9, 15) <= now.time() < _dt.time(15, 30):
        return []
    score_fn = score_fn or _live_score
    if history_fn is None:
        def history_fn(tk):
            from data.fetcher import fetch_single
            return fetch_single(tk, period="2y", interval="1d")
    out = []
    try:
        rows = _store.fetch_open()
        done = _store.kv_get(FADE_KEY, {}, user_id=KV_USER) or {}
    except Exception as e:
        _log.warning("watchlist_at_open: fade check skipped: %s", e)
        return out
    if rows is None or rows.empty:
        return out
    checked = []
    for r in rows.to_dict("records"):
        if not is_new_rule(r):
            continue
        tk = str(r["ticker"])
        try:
            bars = history_fn(tk)
            dates = _bar_dates(bars)
            if dates.empty:
                continue
            day, close = dates.iloc[-1], _num(bars["Close"].iloc[-1])
            if day > now.date() or close is None:
                continue
            if done.get("session") == day.isoformat() and int(r["id"]) in done.get("ids", []):
                continue
            entry = pd.Timestamp(r["timestamp"])
            held = int((dates > entry.date()).sum()) + (entry.strftime("%H:%M") <= FILL_TIME)
            why = None
            if held > MAX_SESSIONS:
                why = f"Held {MAX_SESSIONS} sessions, the longest the rule allows: sold at the close"
            elif _week_end(day):
                score = score_fn(tk)
                if score is None:
                    continue        # retried on the next run
                checked.append((int(r["id"]), day.isoformat()))
                stage = _trend_stage(bars["Close"].dropna())[1] if len(bars) >= 60 else None
                if score < FADE_BELOW:
                    why = f"Score faded to {score:.0f}/90 (below {FADE_BELOW:.0f}): sold at the close"
                elif stage == 4:
                    why = "Trend turned into a downtrend (stage 4): sold at the close"
            if why and _store.close_trade(int(r["id"]), close, why, exit_time=f"{day.isoformat()}T15:30:00"):
                out.append({"ticker": tk, "exit": close, "date": day, "reason": why, "account": r.get("account")})
        except Exception as e:
            _log.warning("watchlist_at_open: fade check for %s skipped: %s", tk, e)
    if checked:
        day_iso = max(d for _, d in checked)
        ids = (done.get("ids", []) if done.get("session") == day_iso else []) + [i for i, d in checked if d == day_iso]
        if not _store.kv_set(FADE_KEY, {"session": day_iso, "ids": ids}, user_id=KV_USER):
            _log.warning("watchlist_at_open: fade check marker not saved; it reruns next time")
    return out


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
    trades in one account. {LABEL_OLD_RULE|LABEL_NEW_RULE|"My picks": {n, closed, wins, avg_pct}}
    (App picks split at NEW_RULE_FROM, 17 Dec 2026, so the old plan's record stays apart); avg_pct
    is the mean % return per trade, closed at exit price, open at ``cur_prices``
    (ticker -> price; an open trade without one is left out)."""
    out = {}
    if trades is None or trades.empty:
        return out
    app = trades.get("strategy", pd.Series("", index=trades.index)).astype(str) == STRATEGY
    new = trades.apply(is_new_rule, axis=1).astype(bool) if "timestamp" in trades.columns else app & False
    for label, g in ((LABEL_OLD_RULE, trades[app & ~new]), (LABEL_NEW_RULE, trades[new]),
                     ("My picks", trades[~app])):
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
