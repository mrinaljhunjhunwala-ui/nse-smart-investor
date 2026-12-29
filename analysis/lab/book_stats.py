"""Leaderboard numbers for the lab's ghost-trading books, after charges, before tax. Pure (pandas only).

scripts/lab_daily.py stores one row a day in lab kv DAILY_KEY:
    {"YYYY-MM-DD": {"books": {book_key: equity ₹}, "avg_stock": level}}
equity = ₹10 lakh + net result (after charges, before tax) of closed trades + open trades as if sold
at that day's close. tax_est is the estimated tax if everything were sold, shown apart.
avg_stock is an equal-weight index of the Nifty 500 (AVG_KEY holds its last prices): each day it
moves by the average daily change of all its stocks, i.e. "the average stock".
"""
from __future__ import annotations

import datetime as _dt

import pandas as pd

from analysis.lab import costs
from analysis.lab.books import CAPITAL

DAILY_KEY = "lab_books_daily"
AVG_KEY = "lab_avg_stock"
GOAL_MONTH_PCT = 30.0
_MAX_DAY_MOVE = 0.5   # a ±50% day is a split or a bad print, not a market move


def results(trades: pd.DataFrame, prices: dict | None = None, as_of: str | None = None) -> pd.DataFrame:
    """Trades with gross / charges / tax / net / net_pct. Closed: at the exit price; open: as if
    sold at prices[ticker] (no price, or bought after as_of, the day of those prices: at entry).
    Empty frame in, empty frame out."""
    if trades is None or trades.empty:
        return pd.DataFrame(columns=["gross", "charges", "tax", "net", "net_pct"])
    prices = prices or {}

    def one(t):
        newer = as_of and str(t["timestamp"])[:10] > str(as_of)[:10]
        out = (t["exit_price"] if t["status"] == "CLOSED" else
               t["price"] if newer else prices.get(t["ticker"], t["price"]))
        return pd.Series(costs.trade_result(float(t["price"]), float(out), int(t["quantity"])))
    return pd.concat([trades.reset_index(drop=True), trades.apply(one, axis=1).reset_index(drop=True)], axis=1)


def equity(trades: pd.DataFrame, prices: dict) -> float:
    r = results(trades, prices)
    return CAPITAL + (float(r["net"].sum()) if len(r) else 0.0)


def cash(trades: pd.DataFrame) -> float:
    """Money not in shares: ₹10 lakh + net result of closed trades - what open trades cost (buy charges in)."""
    if trades is None or trades.empty:
        return CAPITAL
    closed, open_ = trades[trades["status"] == "CLOSED"], trades[trades["status"] != "CLOSED"]
    spent = sum(v + sum(costs._side(v, True).values())
                for v in open_["price"].astype(float) * open_["quantity"].astype(int))
    return CAPITAL + float(results(closed)["net"].sum() if len(closed) else 0.0) - spent


def avg_stock_step(state: dict | None, prices: dict, day: _dt.date) -> dict:
    """Move the average-stock index to `day`. Re-running a day recomputes it from the day before."""
    d = day.isoformat()
    base = (state or {}).get("base") if (state or {}).get("date") == d else state
    if not base or not base.get("prices"):
        return {"date": d, "level": 100.0, "prices": prices, "base": None}
    rets = [p / base["prices"][t] - 1 for t, p in prices.items() if base["prices"].get(t)]
    rets = [r for r in rets if abs(r) < _MAX_DAY_MOVE]
    level = base["level"] * (1 + sum(rets) / len(rets)) if rets else base["level"]
    return {"date": d, "level": round(level, 4), "prices": prices,
            "base": {k: base[k] for k in ("date", "level", "prices")}}


def _before(daily: dict, d: str, pick):
    """Last value `pick(row)` on a date before d (None if none)."""
    vals = [pick(daily[k]) for k in sorted(daily) if k < d]
    vals = [v for v in vals if v is not None]
    return vals[-1] if vals else None


def _on_or_before(daily: dict, d: str, pick):
    return _before(daily, d + "~", pick)   # "~" sorts after any date suffix


def summary(book_key: str, trades: pd.DataFrame, prices: dict, daily: dict, today: _dt.date,
            as_of: str | None = None) -> dict:
    """One leaderboard row (numbers; the page formats them). Percent values are in %."""
    daily = daily or {}
    r = results(trades, prices, as_of)
    closed = r[r["status"] == "CLOSED"] if len(r) else r
    eq = CAPITAL + (float(r["net"].sum()) if len(r) else 0.0)
    month0 = today.replace(day=1).isoformat()

    def book_eq(row):
        return (row.get("books") or {}).get(book_key)

    def lvl(row):
        return row.get("avg_stock")
    seen = [k for k in sorted(daily) if book_eq(daily[k]) is not None]
    start_eq = _before(daily, month0, book_eq) or CAPITAL   # no row before this month: it started this month
    lvl_now = _on_or_before(daily, today.isoformat(), lvl)
    lvl_m0 = _before(daily, month0, lvl) or next((lvl(daily[k]) for k in sorted(daily) if k >= month0), None)
    lvl_s0 = lvl(daily[seen[0]]) if seen else None

    def pct(a, b):
        return (a / b - 1) * 100 if a is not None and b else None
    vs = []
    for _, t in closed.iterrows():
        a = _before(daily, str(t["timestamp"])[:10], lvl)
        b = _on_or_before(daily, str(t["exit_time"])[:10], lvl)
        if a and b:
            vs.append(float(t["gross"]) / (float(t["price"]) * int(t["quantity"])) * 100 - pct(b, a))
    n = len(closed)
    return {"equity": eq, "open": int((r["status"] == "OPEN").sum()) if len(r) else 0, "closed": n,
            "win_rate": float((closed["net"] > 0).mean() * 100) if n else None,
            "avg_net": float(closed["net"].mean()) if n else None,
            "avg_net_pct": float(closed["net_pct"].mean()) if n else None,
            "month_pct": pct(eq, start_eq), "avg_stock_month_pct": pct(lvl_now, lvl_m0),
            "since_pct": pct(eq, CAPITAL), "avg_stock_since_pct": pct(lvl_now, lvl_s0),
            "vs_avg_per_trade": sum(vs) / len(vs) if vs else None, "since": seen[0] if seen else None,
            "tax_est": float(r["tax"].sum()) if len(r) else 0.0}
