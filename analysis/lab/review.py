"""Review each closed lab book trade with one plain label, worked out from prices. Pure.

Labels (first that applies):
  sold too late   its best close while held was 10%+ above the buy price, yet it sold under +3%
  sold too early  it sold on a stop or target, and within the next 10 sessions a close was 5%+ above
                  the sale price ("pending review" until 10 sessions have passed, unless that already happened)
  right           P&L after charges above zero and better than the average stock over the same days
  lagged          P&L after charges above zero, but less than the average stock made
  wrong market    a loss, but the average stock fell about as much or more (within 1 point)
  wrong           a loss, and worse than the average stock
Without average-stock data for those days, a gain counts as "right" and a loss as "wrong".
scripts/lab_daily.py stores one record per trade id in lab kv REVIEW_KEY. The same definitions are in
.claude/skills/lab-explain-review/SKILL.md.
"""
from __future__ import annotations

import re
from collections import Counter

import pandas as pd

from analysis.lab import costs
from analysis.lab.explain import band, market_of

REVIEW_KEY = "lab_reviews"
WAIT_SESSIONS = 10
PENDING = "pending review"
LABELS = ("right", "lagged", "wrong market", "wrong", "sold too early", "sold too late")
MIN_TRADES = 5
_HINTS = (("sold too late", "Many winners were given back: lock in profits sooner (a +10% target or a trailing stop)."),
          ("sold too early", "The price often kept rising after the sale: the stops or targets look too tight."),
          ("wrong market", "Many losses came with the whole market falling: add a market filter "
                           "(buy less when Nifty is below its 200-day average)."),
          ("wrong", "Losers also did worse than the average stock: the entry rule looks weak."))


def _level(daily: dict, d: str, before: bool):
    keys = [k for k in sorted(daily or {}) if (k < d if before else k <= d)
            and (daily[k] or {}).get("avg_stock") is not None]
    return daily[keys[-1]]["avg_stock"] if keys else None


def review(trade: dict, bars: pd.DataFrame | None, daily: dict) -> dict:
    """Label one closed trade. bars: the stock's daily prices (to entry and past the exit); daily: the
    book_stats.DAILY_KEY rows ({date: {"avg_stock": level, ...}})."""
    entry, out, qty = float(trade["price"]), float(trade["exit_price"]), int(trade["quantity"])
    d_in, d_out = str(trade["timestamp"])[:10], str(trade["exit_time"])[:10]
    res = costs.trade_result(entry, out, qty)
    a, b = _level(daily, d_in, True), _level(daily, d_out, False)
    avg_pct = (b / a - 1) * 100 if a and b else None
    best_pct = after_pct = None
    n_after = 0
    if bars is not None and len(bars) and "Close" in bars:
        days = pd.Series([pd.Timestamp(i).date().isoformat() for i in bars.index], index=bars.index)
        c = bars["Close"]
        held, after = c[(days >= d_in) & (days <= d_out)].dropna(), c[days > d_out].dropna().iloc[:WAIT_SESSIONS]
        best_pct = (float(held.max()) / entry - 1) * 100 if len(held) else None
        n_after = len(after)
        after_pct = (float(after.max()) / out - 1) * 100 if n_after else None
    stock_pct = (out / entry - 1) * 100
    by_level = bool(re.search(r"stop|target", str(trade.get("exit_reason") or ""), re.I))
    net_pct = res["net_pct"]
    if best_pct is not None and best_pct >= 10 and stock_pct < 3:
        label = "sold too late"
    elif by_level and after_pct is not None and after_pct >= 5:
        label = "sold too early"
    elif by_level and n_after < WAIT_SESSIONS:
        label = PENDING
    elif res["net"] > 0:
        label = "right" if avg_pct is None or net_pct > avg_pct else "lagged"
    elif avg_pct is not None and avg_pct < 0 and avg_pct <= net_pct + 1:
        label = "wrong market"
    else:
        label = "wrong"
    rec = {"label": label, "net": res["net"], "net_pct": net_pct, "stock_pct": round(stock_pct, 2),
           "avg_pct": None if avg_pct is None else round(avg_pct, 2),
           "best_pct": None if best_pct is None else round(best_pct, 2),
           "after_pct": None if after_pct is None else round(after_pct, 2), "sessions_after": n_after,
           "by_level": by_level}
    return dict(rec, text=describe(rec))


def with_call(rec: dict, why: dict | None) -> dict:
    """Add the call's score band and market (for the lab's own record next to the replay odds)."""
    s = (why or {}).get("score") or {}
    falling = market_of(why)
    return dict(rec, band=band(s.get("total")),
                market=None if falling is None else "falling" if falling else "rising")


def describe(r: dict) -> str:
    def p(x):
        return "n/a" if x is None else f"{x:+.1f}%"
    bits = [f"P&L after charges {p(r['net_pct'])} (₹{r['net']:,.0f})", f"the stock {p(r['stock_pct'])}",
            f"the average stock {p(r['avg_pct'])} over the same days",
            f"best close while held {p(r['best_pct'])} vs the buy price"]
    if r.get("by_level"):
        bits.append(f"best close in the {r['sessions_after']} sessions after the sale {p(r['after_pct'])} "
                    "vs the sale price")
    return f"{r['label'].capitalize()}: " + "; ".join(bits) + "."


def suggest(labels) -> list[str]:
    """Plain 'what this suggests' lines from a book's review labels."""
    done = [x for x in labels if x and x != PENDING]
    if len(done) < MIN_TRADES:
        return [f"Too few reviewed trades to see a pattern yet ({len(done)}; needs {MIN_TRADES})."]
    n = Counter(done)
    out = [msg for lab, msg in _HINTS if n[lab] >= max(2, 0.25 * len(done))]
    return out or ["No clear weakness yet."]
