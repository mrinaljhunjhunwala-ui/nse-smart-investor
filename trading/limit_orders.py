"""trading/limit_orders.py — hand-placed paper buys happen only at a price the stock really traded.

A typed price is the most you will pay. If the market is open, the live quote is recent and at or
below it, the trade opens now at the live price. Otherwise the order waits in kv ORDERS_KEY and
process() fills it from 1-minute prices printed after it was placed (so earlier prices of the same
day never count). It lapses at the end of its session if the price was never reached.
With no typed price it means "buy at the current price": the live price when it is recent, else the
first real price afterwards, up to 0.5% above the last one seen.

Before this (PGIL, 29 Dec 2026) any typed price opened a trade at once, market open or shut.
No Streamlit here.
"""
from __future__ import annotations

import datetime as _dt
import json
import logging
import urllib.request
import uuid
from typing import Callable, Optional

import pandas as pd

import trade_store as _store
from utils import kv
from utils.nse_holidays import is_trading_day

_log = logging.getLogger(__name__)

ORDERS_KEY = "paper_limit_orders"
LAPSED_KEY = "paper_limit_orders_lapsed"
KV_USER = "_system"
LAPSED_KEEP = 20
QUOTE_MAX_AGE_S = 180          # an older quote can't open a trade on the spot
BUFFER = 0.005                 # no typed price: pay at most 0.5% above the last price seen
GIVE_UP_DAYS = 7               # Yahoo keeps 1-minute prices for about a week
_IST = _dt.timezone(_dt.timedelta(hours=5, minutes=30))
_OPEN, _CLOSE, _SETTLED = _dt.time(9, 15), _dt.time(15, 30), _dt.time(16, 0)


def now_ist() -> _dt.datetime:
    return _dt.datetime.now(_IST).replace(tzinfo=None)


def market_open(now: _dt.datetime) -> bool:
    return is_trading_day(now.date()) and _OPEN <= now.time() < _CLOSE


def session_for(now: _dt.datetime) -> _dt.date:
    """The session an order placed at `now` works in."""
    day = now.date()
    if is_trading_day(day) and now.time() < _CLOSE:
        return day
    day += _dt.timedelta(days=1)
    while not is_trading_day(day):
        day += _dt.timedelta(days=1)
    return day


def _fresh_price(quote: Optional[dict], now: _dt.datetime) -> Optional[float]:
    """The quote's price when it is recent enough to trade on, else None."""
    if not quote or not quote.get("price") or quote.get("eod"):
        return None
    if quote.get("as_of"):
        try:
            seen = _dt.datetime.fromisoformat(str(quote["as_of"]))
            if seen.tzinfo:
                seen = seen.astimezone(_IST).replace(tzinfo=None)
            if (now - seen).total_seconds() > QUOTE_MAX_AGE_S:
                return None
        except ValueError:
            return None
    return float(quote["price"])


def _live_quote(ticker: str) -> Optional[dict]:
    try:
        from utils.live_price import get_live_quote
        return get_live_quote(ticker)
    except Exception as e:
        _log.debug("limit_orders: no quote for %s: %s", ticker, e)
        return None


def submit(ticker: str, qty: int, account: str, limit: Optional[float], levels: Callable,
           reason: str = "", strategy: str = "Manual", ref: Optional[float] = None,
           now: Optional[_dt.datetime] = None, quote_fn: Optional[Callable] = None) -> dict:
    """Buy now, or leave a waiting order.

    levels(price) -> (stop, target); either may be None. ref: a last-known price, used only when
    there is no quote and no typed price. Returns {"status": "filled", "id", "price"} or
    {"status": "waiting", "price" (the most to pay), "day"}. Raises ValueError with a plain reason."""
    now = now or now_ist()
    if int(qty) < 1:
        raise ValueError("Quantity must be at least 1.")
    quote = (quote_fn or _live_quote)(ticker)
    live = _fresh_price(quote, now) if market_open(now) else None
    lim = float(limit) if limit else None
    if live and (lim is None or live <= lim):
        sl, tp = levels(live)
        tid = _store.open_trade(ticker, round(live, 2), int(qty), sl, tp, reason=reason,
                                account=account, strategy=strategy)
        return {"status": "filled", "id": tid, "price": round(live, 2)}
    if lim is None:
        last = (quote or {}).get("price") or ref
        if not last:
            raise ValueError("No price available right now. Type the most you want to pay.")
        lim = float(last) * (1 + BUFFER)
    lim = round(lim, 2)
    sl, tp = levels(lim)
    if sl and sl >= lim:
        raise ValueError(f"The stop ₹{sl:,.2f} must be below your price ₹{lim:,.2f}.")
    if tp and tp <= lim:
        raise ValueError(f"The target ₹{tp:,.2f} must be above your price ₹{lim:,.2f}.")
    day = session_for(now)
    order = {"id": uuid.uuid4().hex[:8], "ticker": ticker, "account": account, "qty": int(qty),
             "limit": lim, "sl": sl, "tp": tp, "reason": reason, "strategy": strategy,
             "placed_at": now.isoformat(timespec="seconds"), "day": day.isoformat()}
    try:
        kv.update(ORDERS_KEY, lambda cur: (cur or []) + [order], user_id=KV_USER)
    except Exception as e:
        raise ValueError("Order not saved (database unavailable).") from e
    return {"status": "waiting", "price": lim, "day": day}


def pending(account: Optional[str] = None) -> list:
    try:
        orders = _store.kv_get(ORDERS_KEY, [], user_id=KV_USER) or []
    except Exception as e:
        _log.debug("limit_orders: orders unreadable: %s", e)
        return []
    return [o for o in orders if account is None or o.get("account") == account]


def lapsed(account: Optional[str] = None) -> list:
    try:
        orders = _store.kv_get(LAPSED_KEY, [], user_id=KV_USER) or []
    except Exception as e:
        _log.debug("limit_orders: lapsed list unreadable: %s", e)
        return []
    return [o for o in orders if account is None or o.get("account") == account]


def cancel(order_id: str) -> None:
    kv.update(ORDERS_KEY, lambda cur: [o for o in cur or [] if o.get("id") != order_id], user_id=KV_USER)


def minute_bars(ticker: str) -> pd.DataFrame:
    """About a week of 1-minute Open/Low from Yahoo, indexed in IST. Raises when unreachable."""
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?interval=1m&range=8d"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=8) as r:
        res = json.loads(r.read())["chart"]["result"][0]
    q = res["indicators"]["quote"][0]
    idx = [_dt.datetime.fromtimestamp(t, _IST).replace(tzinfo=None) for t in res.get("timestamp") or []]
    return pd.DataFrame({"Open": q.get("open") or [], "Low": q.get("low") or []}, index=idx).dropna()


def decide(order: dict, bars: Optional[pd.DataFrame], now: _dt.datetime) -> dict:
    """Pure: {"status": "pending" | "lapsed" (+why) | "filled" (+price, at)}."""
    day = _dt.date.fromisoformat(order["day"])
    start = max(_dt.datetime.fromisoformat(order["placed_at"]), _dt.datetime.combine(day, _OPEN))
    end = _dt.datetime.combine(day, _CLOSE)
    lim = float(order["limit"])
    traded_that_day = False
    if bars is not None and len(bars):
        for at, bar in bars.iterrows():
            if at.date() != day:
                continue
            traded_that_day = True
            if start <= at < end and bar["Low"] <= lim:
                return {"status": "filled", "price": round(min(float(bar["Open"]), lim), 2), "at": at}
    over = now >= _dt.datetime.combine(day, _SETTLED)   # leave time for a late price feed
    if over and traded_that_day:
        return {"status": "lapsed", "why": f"the price never came down to ₹{lim:,.2f}"}
    if (now.date() - day).days > GIVE_UP_DAYS:
        return {"status": "lapsed", "why": "no prices found for that day"}
    return {"status": "pending"}


def process(now: Optional[_dt.datetime] = None, bars_fn: Optional[Callable] = None) -> dict:
    """Fill or lapse the waiting orders. Safe to run again. Never raises."""
    counts = {"filled": 0, "lapsed": 0, "pending": 0}
    now = now or now_ist()
    orders = pending()
    if not orders:
        return counts
    done, gone = [], []
    for o in orders:
        try:
            r = decide(o, (bars_fn or minute_bars)(o["ticker"]), now)
            if r["status"] == "pending":
                counts["pending"] += 1
                continue
            if r["status"] == "lapsed":
                gone.append(dict(o, why=r["why"]))
                done.append(o["id"])
                counts["lapsed"] += 1
                continue
            mark = f"order {o['id']}"
            have = _store.load_by_account(o["account"])
            if have is None or have.empty or not have["reason"].astype(str).str.contains(mark).any():
                px, ts, sl, tp = r["price"], r["at"].isoformat(timespec="seconds"), o.get("sl"), o.get("tp")
                reason = f"{o.get('reason') or 'Paper order'} · waited for ₹{o['limit']:,.2f} ({mark})"
                kw = dict(reason=reason, account=o["account"], strategy=o.get("strategy") or "Manual",
                          timestamp=ts)
                if sl and px <= sl:   # fell straight past the stop: bought and sold at once
                    tid = _store.open_trade(o["ticker"], px, o["qty"], None, None, **kw)
                    _store.close_trade(tid, px, "Bought at or below the stop: sold straight away", exit_time=ts)
                else:
                    _store.open_trade(o["ticker"], px, o["qty"], sl, tp, **kw)
            done.append(o["id"])
            counts["filled"] += 1
        except Exception as e:
            _log.warning("limit_orders: %s kept waiting: %s", o.get("ticker"), e)
            counts["pending"] += 1
    try:
        if done:   # only these: an order placed meanwhile stays
            kv.update(ORDERS_KEY, lambda cur: [o for o in cur or [] if o.get("id") not in done], user_id=KV_USER)
        if gone:
            kv.update(LAPSED_KEY, lambda cur: ((cur or []) + gone)[-LAPSED_KEEP:], user_id=KV_USER)
    except Exception as e:
        _log.error("limit_orders: list not saved (%s); the next run skips recorded fills", e)
    return counts
