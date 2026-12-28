"""analysis/method_scoreboard.py — the simple live scoreboard at the top of Verdict Calibration.

One row per way of picking stocks, one cell per month: how many rupees it ended ahead of (+) or behind (-)
the average stock for every ₹100, after charges, before tax. The sign, the colour and the words always say
the same thing. Under it, the stocks behind each result.

Live records only, never replays:
  * Main score and Lab score = each app's own BUY calls, every one held 5 sessions, in the month the call was
    made. Same measure, same charges, same average stock, and in the month Lab started both count from Lab's
    first day, so the two can be compared.
  * Steady climbers has no logged calls, only a Lab account, so it shows the change of the account's value over
    the month (analysis/lab/book_stats rows). That is a different measure: "kind" keeps it apart on the page.
Pure: no Streamlit, no I/O.
"""
from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional

import pandas as pd

from analysis.app_scorecard import ROUND_TRIP_PCT, _buys, _f
from analysis.lab.books import CAPITAL

MIN_DAYS = 5        # a month with fewer days of results is marked "few days"
CALLS, ACCOUNT = "calls", "account"
# key, name, plain words, kind, lab book key (accounts only)
METHODS = (
    ("main", "Main score", "Main app's BUY calls, each held 1 week", CALLS, None),
    ("lab", "Lab score", "Lab app's BUY calls, each held 1 week", CALLS, None),
    ("lab_steady", "Steady climbers", "Lab account: price rose smoothly for 6 months", ACCOUNT, "steady"),
)


def call_ledgers(main: Optional[pd.DataFrame], lab: Optional[pd.DataFrame]) -> Dict[str, Any]:
    """{"main", "lab", "start"}: both apps' calls ready to compare. The lab stores no average-stock result, so
    its calls get the main app's figure for the same day. "start" = Lab's first graded day (None before it)."""
    main = main if main is not None else pd.DataFrame()
    lab = lab.copy() if lab is not None else pd.DataFrame()
    if not lab.empty and {"logged_date", "ew_ret_5d"} <= set(main.columns):
        ew = main.assign(d=main["logged_date"].astype(str).str[:10]).groupby("d")["ew_ret_5d"].first()
        lab["ew_ret_5d"] = lab["logged_date"].astype(str).str[:10].map(ew)
    g = _graded_buys(lab)
    start = str(g["day"].min()) if len(g) else None
    if start and not main.empty:
        day = main["logged_date"].astype(str).str[:10]
        main = main[(day.str[:7] != start[:7]) | (day >= start)]
    return {"main": main, "lab": lab, "start": start}


def _graded_buys(ledger: Optional[pd.DataFrame]) -> pd.DataFrame:
    """BUY calls with a 5-session result: month, day, ticker, net % (after charges), gap to the average stock."""
    d = _buys(ledger)
    if d.empty or not {"ret_5d", "ew_ret_5d"} <= set(d.columns):
        return pd.DataFrame(columns=["month", "day", "ticker", "net", "gap"])
    day = d["logged_date"].astype(str).str[:10]
    net = pd.to_numeric(d["ret_5d"], errors="coerce") - ROUND_TRIP_PCT
    out = pd.DataFrame({"month": day.str[:7], "day": day, "ticker": d["ticker"].astype(str), "net": net,
                        "gap": net - pd.to_numeric(d["ew_ret_5d"], errors="coerce")})
    return out.dropna(subset=["net", "gap"])


def call_months(ledger: Optional[pd.DataFrame]) -> Dict[str, Dict[str, Any]]:
    """{"YYYY-MM": {"gap", "days"}} for one app's BUY calls."""
    return {m: {"gap": float(g["gap"].mean()), "days": int(g["day"].nunique())}
            for m, g in _graded_buys(ledger).groupby("month")}


def book_months(daily: Optional[dict], book: str) -> Dict[str, Dict[str, Any]]:
    """{"YYYY-MM": {"gap", "days"}} for one Lab account. A month starts from the last value before it;
    the account's first month starts from its opening ₹10 lakh and that first day's average stock."""
    pts = []
    for d in sorted(daily or {}):
        r = daily[d]
        if isinstance(r, dict):
            eq, lvl = _f((r.get("books") or {}).get(book)), _f(r.get("avg_stock"))
            if eq and lvl:
                pts.append((d[:7], eq, lvl))
    out: Dict[str, Dict[str, Any]] = {}
    if not pts:
        return out
    base = (CAPITAL, pts[0][2])
    for m in sorted({p[0] for p in pts}):
        rows = [p for p in pts if p[0] == m]
        _, eq, lvl = rows[-1]
        out[m] = {"gap": (eq / base[0] - lvl / base[1]) * 100, "days": len(rows)}
        base = (eq, lvl)
    return out


def scoreboard(calls: Dict[str, Any], daily: Optional[dict], n_months: int = 6) -> Dict[str, Any]:
    """{"months": [oldest .. newest], "rows": [{"key", "name", "about", "kind", "cells": {month: {...}}}]}"""
    rows = [{"key": k, "name": name, "about": about, "kind": kind,
             "cells": call_months(calls[k]) if kind == CALLS else book_months(daily, book)}
            for k, name, about, kind, book in METHODS]
    have = sorted({m for r in rows for m in r["cells"]})
    return {"months": have[-n_months:], "rows": rows}


def cell_words(cell: Optional[Dict[str, Any]]) -> tuple:
    """(text, tone) with tone "ahead" / "behind" / "level" / "none". Whole rupees per ₹100; under half a
    rupee either way is "level", so a plus is always ahead and a minus always behind."""
    if not cell:
        return "no results", "none"
    v = cell["gap"]
    if abs(v) < 0.5:
        return "level", "level"
    r = max(1, int(abs(v) + 0.5))
    return (f"+₹{r}", "ahead") if v > 0 else (f"−₹{r}", "behind")


def _split(items: List[Dict[str, Any]], top: int) -> Dict[str, Any]:
    items = sorted(items, key=lambda x: -x["pct"])
    up, down = [x for x in items if x["pct"] > 0], [x for x in items if x["pct"] <= 0]
    return {"n": len(items), "n_up": len(up), "n_down": len(down), "up": up[:top], "down": down[::-1][:top]}


def call_stocks(ledger: Optional[pd.DataFrame], month: str, top: int = 3) -> Dict[str, Any]:
    """The month's best and worst BUY calls. A stock called on several days counts once, at its average."""
    g = _graded_buys(ledger)
    g = g[g["month"] == month]
    return _split([{"ticker": t, "pct": float(v)} for t, v in g.groupby("ticker")["net"].mean().items()], top)


def book_stocks(results: Optional[pd.DataFrame], month: str, top: int = 3) -> Dict[str, Any]:
    """Best and worst trades an account held at any time in the month. results = book_stats.results(...):
    net_pct is the result at the sale, or at the latest price while it is still held. A stock bought twice
    counts once, at its average."""
    items = []
    for _, t in (results if results is not None else pd.DataFrame()).iterrows():
        closed = str(t.get("status") or "").upper() == "CLOSED"
        sold = str(t.get("exit_time") or "")[:7] if closed else "9999-99"
        pct = _f(t.get("net_pct"))
        if pct is not None and str(t.get("timestamp") or "")[:7] <= month <= sold:
            items.append((str(t["ticker"]), pct))
    by: Dict[str, List[float]] = {}
    for ticker, pct in items:
        by.setdefault(ticker, []).append(pct)
    return _split([{"ticker": k, "pct": sum(v) / len(v)} for k, v in by.items()], top)


def stocks_line(s: Dict[str, Any], name: Callable[[str], str] = str) -> Dict[str, str]:
    """Plain words for one split: {"count", "up", "down"}."""
    def words(xs):
        return ", ".join(f"{name(x['ticker'])} {x['pct']:+.1f}%".replace("-", "−") if x["pct"] < 0
                         else f"{name(x['ticker'])} {x['pct']:+.1f}%" for x in xs) or "none"
    return {"count": f"{s['n']} stock{'' if s['n'] == 1 else 's'}: {s['n_up']} up, {s['n_down']} down",
            "up": words(s["up"]), "down": words(s["down"])}
