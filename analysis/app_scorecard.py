"""analysis/app_scorecard.py — one answer to "is each part of the app making money vs the average stock,
after charges?" (owner review, 21 Dec 2026).

Every row is one source (paper trades, main-app BUY calls, Tomorrow's Watchlist, Lab books, re-buy
signals, holding-guard flags, real portfolios). Each gets the same numbers for three windows:
n, % that made money, average return after ROUND_TRIP_PCT charges (before tax), the equal-weight
average NSE stock over the same dates (never the Nifty), the difference and a plain verdict.

Windows. Calls (ledger, re-buy, guard): 1 week = 5 sessions after the call, 1 month = 20 sessions,
since start = the longest graded horizon of each call. Trades: closed in the last 7 / 30 days / ever.
Value curves (Lab books, portfolios): change over the last 5 / 20 recorded days / since the first.

Reuses graded numbers already stored (verdict_forward_returns + universe_ew_returns, the Lab's daily
average-stock index, the re-buy and guard ledgers). Pure: no Streamlit, no I/O.
"""
from __future__ import annotations

import datetime as _dt
import math
import re
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

ROUND_TRIP_PCT = 0.3        # brokerage + taxes + slippage, buy and sell, in % (owner: ~0.3%)
MIN_N = 30                  # below this, "Too early"
LEVEL_BAND = 0.5            # within ±0.5 percentage points of the average stock = "About level"
HIGH_BAR_FROM = "2026-12-17"
WINDOWS = (("w1", "1 week"), ("m1", "1 month"), ("all", "Since start"))
_CALL_H = {"w1": 5, "m1": 20}
_CURVE_DAYS = {"w1": 5, "m1": 20}
_FILL_RE = re.compile(r"actual fill was ₹\s*([\d,]+(?:\.\d+)?)")
PORTFOLIO_VALUE_KEY = "portfolio_value_daily"


def _f(x: Any) -> Optional[float]:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def verdict(n: int, diff: Optional[float], min_n: int = MIN_N) -> str:
    if n < min_n or diff is None:
        return f"Too early (n < {min_n})"
    if diff > LEVEL_BAND:
        return "Beating"
    if diff < -LEVEL_BAND:
        return "Lagging"
    return "About level"


def stats(pairs: Iterable[Tuple[Any, Any]], min_n: int = MIN_N) -> Dict[str, Any]:
    """pairs: (our % after charges, average stock % over the same dates). Pairs missing either are
    dropped. diff = ours − market, in percentage points."""
    p = [(a, b) for a, b in ((_f(x), _f(y)) for x, y in pairs) if a is not None and b is not None]
    n = len(p)
    ours = sum(a for a, _ in p) / n if n else None
    mkt = sum(b for _, b in p) / n if n else None
    diff = ours - mkt if n else None
    return {"n": n, "win_pct": sum(a > 0 for a, _ in p) / n * 100 if n else None,
            "avg_pct": ours, "avg_stock_pct": mkt, "diff": diff, "verdict": verdict(n, diff, min_n)}


def _row(source: str, windows: Dict[str, Dict[str, Any]], note: str = "") -> Dict[str, Any]:
    return {"source": source, "note": note, **{k: windows.get(k) or stats([]) for k, _ in WINDOWS}}


# ── Ledger calls (main-app BUYs, Tomorrow's Watchlist) ────────────────────────
def _call_windows(df: pd.DataFrame, cost: float = ROUND_TRIP_PCT) -> Dict[str, Dict[str, Any]]:
    out = {}
    for k, h in _CALL_H.items():
        r, e = df.get(f"ret_{h}d"), df.get(f"ew_ret_{h}d")
        out[k] = stats([] if r is None or e is None else zip(pd.to_numeric(r, errors="coerce") - cost, e))
    longest = []
    for _, row in df.iterrows():
        for h in (250, 60, 20, 5):
            r, e = _f(row.get(f"ret_{h}d")), _f(row.get(f"ew_ret_{h}d"))
            if r is not None and e is not None:
                longest.append((r - cost, e))
                break
    out["all"] = stats(longest)
    return out


def _buys(ledger: pd.DataFrame) -> pd.DataFrame:
    if ledger is None or ledger.empty or not {"verdict", "source", "logged_date"} <= set(ledger.columns):
        return pd.DataFrame()
    d = ledger[(ledger["verdict"].astype(str).str.strip().str.upper().isin(["BUY", "STRONG BUY"]))
               & (ledger["source"] != "tomorrow_watchlist")]
    return d.sort_values("logged_date", kind="stable").drop_duplicates(["logged_date", "ticker"])


def main_buy_rows(ledger: pd.DataFrame) -> List[Dict[str, Any]]:
    """High-bar BUYs (score 75+ and an uptrend, from 17 Dec) and the BUYs logged before that."""
    d = _buys(ledger)
    if d.empty:
        return [_row("Main app · BUY 75+ in an uptrend (since 17 Dec)", {}),
                _row("Main app · BUY calls before 17 Dec", {})]
    day = d["logged_date"].astype(str)
    score = pd.to_numeric(d.get("composite_score"), errors="coerce")
    stage = pd.to_numeric(d.get("lab_stage"), errors="coerce")
    high = (day >= HIGH_BAR_FROM) & (score >= 75) & (stage == 2)
    return [_row("Main app · BUY 75+ in an uptrend (since 17 Dec)", _call_windows(d[high])),
            _row("Main app · BUY calls before 17 Dec", _call_windows(d[day < HIGH_BAR_FROM]))]


def watchlist_rows(ledger_with_buckets: pd.DataFrame) -> List[Dict[str, Any]]:
    """Tomorrow's Watchlist long picks: breakouts and bullish reversals (ledger rows with `bucket`)."""
    d = ledger_with_buckets
    out = []
    for b, label in (("breakout", "breakouts"), ("reversal_bull", "bullish reversals")):
        g = (d[(d["source"] == "tomorrow_watchlist") & (d.get("bucket") == b)]
             if d is not None and not d.empty and "bucket" in d.columns else pd.DataFrame())
        if not g.empty:
            g = g.sort_values("logged_date", kind="stable").drop_duplicates(["logged_date", "ticker"])
        out.append(_row(f"Tomorrow's Watchlist · {label}", _call_windows(g) if not g.empty else {}))
    return out


def main_vs_lab_rows(main_ledger: pd.DataFrame, lab_ledger: pd.DataFrame) -> List[Dict[str, Any]]:
    """Main's and Lab's BUY calls and watchlist picks side by side, counted only from the day each
    Lab list began, so both face the same market. `lab_ledger` is analysis.lab.ledger_read.lab_ledger."""
    out: List[Dict[str, Any]] = []
    have = lab_ledger is not None and not lab_ledger.empty and main_ledger is not None and not main_ledger.empty
    for label, bucket, main_source, lab_source in (
            ("BUY calls", None, None, "lab_top_picks"),
            ("Watchlist breakouts", "breakout", "tomorrow_watchlist", "lab_tomorrow_watchlist"),
            ("Watchlist bullish reversals", "reversal_bull", "tomorrow_watchlist", "lab_tomorrow_watchlist")):
        lab = lab_ledger[lab_ledger["source"] == lab_source] if have else pd.DataFrame()
        if not lab.empty and bucket:
            lab = lab[lab["bucket"] == bucket]
        elif not lab.empty:
            lab = _buys(lab)
        if lab.empty:
            continue
        start = str(lab["logged_date"].astype(str).min())
        main = main_ledger[main_ledger["logged_date"].astype(str) >= start]
        if bucket:
            main = (main[(main["source"] == main_source) & (main["bucket"] == bucket)]
                    if "bucket" in main.columns else main.iloc[0:0])
        else:
            main = _buys(main)
        note = f"both from {pd.Timestamp(start):%d %b}"
        for app, g in (("Main", main), ("Lab", lab)):
            if not g.empty:
                g = g.sort_values("logged_date", kind="stable").drop_duplicates(["logged_date", "ticker"])
            out.append(_row(f"Same days · {label} · {app}", _call_windows(g) if not g.empty else {}, note))
    return out


# ── Average-stock index (Lab daily kv: {date: {"avg_stock": level, "books": {...}}}) ──
def avg_levels(daily: Optional[dict]) -> Dict[str, float]:
    return {d: float(r["avg_stock"]) for d, r in (daily or {}).items()
            if isinstance(r, dict) and _f(r.get("avg_stock"))}


def ew_levels(ledger: Optional[pd.DataFrame], lab: Optional[Dict[str, float]] = None) -> Dict[str, float]:
    """A longer average-stock index: chain the ledger's per-day equal-weight 1-session moves
    (universe_ew_returns.ew_ret_1d, close of day d to the next session), then continue with the
    Lab's daily index after it ends. Shortcut: a day with no logged calls has no move, so its
    move is missing from the chain; most sessions since Nov 2026 have calls."""
    from utils.nse_holidays import NSE_HOLIDAYS
    out: Dict[str, float] = {}
    if ledger is not None and not ledger.empty and {"logged_date", "ew_ret_1d"} <= set(ledger.columns):
        e = pd.to_numeric(ledger.groupby(ledger["logged_date"].astype(str))["ew_ret_1d"].first(), errors="coerce")
        hol = sorted(str(h) for h in NSE_HOLIDAYS)
        lvl = 100.0
        for d, r in e.dropna().sort_index().items():
            out.setdefault(d, lvl)
            lvl = out[d] * (1 + float(r) / 100)
            out[str(pd.Timestamp(np.busday_offset(d, 1, roll="forward", holidays=hol)).date())] = lvl
    lab = lab or {}
    if not out:
        return dict(lab)
    last = max(out)
    anchor = [d for d in sorted(lab) if d <= last]
    if anchor:
        for d in sorted(lab):
            if d > last:
                out[d] = out[last] * lab[d] / lab[anchor[-1]]
    return out


def avg_change(levels: Dict[str, float], d0: str, d1: str, evening_before: bool = False) -> Optional[float]:
    """% move of the average stock from the last level on/before d0 to the last on/before d1.
    evening_before: start from the last level before d0, as the Lab does (a trade bought at the open
    lives through that whole day, so the average stock should too)."""
    a = [levels[d] for d in sorted(levels) if d < d0 or (d == d0 and not evening_before)]
    b = [levels[d] for d in sorted(levels) if d <= d1]
    return (b[-1] / a[-1] - 1) * 100 if a and b and a[-1] else None


# ── Paper trades ──────────────────────────────────────────────────────────────
def real_fill(exit_reason: Any) -> Optional[float]:
    """The real stop-out fill kept in exit_reason when a loss was booked at -8% on 21 Dec."""
    m = _FILL_RE.search(str(exit_reason or ""))
    return float(m.group(1).replace(",", "")) if m else None


def _trade_pct(entry: float, out: float, action: str, cost: float) -> float:
    pct = (out / entry - 1) * 100
    return (-pct if str(action).upper() == "SELL" else pct) - cost


def paper_rows(trades: pd.DataFrame, levels: Dict[str, float], today: _dt.date,
               cost: float = ROUND_TRIP_PCT, evening_before: bool = False) -> List[Dict[str, Any]]:
    """Closed paper trades, booked result. The note gives the same 'since start' at real fills."""
    if trades is None or trades.empty or "status" not in trades.columns:
        return [_row("Paper trades · My Account", {})]
    c = trades[trades["status"].astype(str).str.upper() == "CLOSED"]
    booked, real = {k: [] for k, _ in WINDOWS}, []
    for _, t in c.iterrows():
        e, x = _f(t.get("price")), _f(t.get("exit_price"))
        d0, d1 = str(t.get("timestamp") or "")[:10], str(t.get("exit_time") or "")[:10]
        if not e or not x or not d1:
            continue
        mkt = avg_change(levels, d0, d1, evening_before)
        pair = (_trade_pct(e, x, t.get("action", "BUY"), cost), mkt)
        age = (today - _dt.date.fromisoformat(d1)).days
        booked["all"].append(pair)
        if age <= 30:
            booked["m1"].append(pair)
        if age <= 7:
            booked["w1"].append(pair)
        rf = real_fill(t.get("exit_reason"))
        real.append((_trade_pct(e, rf or x, t.get("action", "BUY"), cost), mkt))
    note = ""
    if any(real_fill(r) for r in c.get("exit_reason", [])):
        s = stats(real)
        if s["avg_pct"] is not None:
            note = (f"Some stop-outs were booked at -8% on 21 Dec. At the real fills, since start "
                    f"averages {s['avg_pct']:+.2f}% vs the average stock {s['avg_stock_pct']:+.2f}%.")
    return [_row("Paper trades · My Account", {k: stats(v) for k, v in booked.items()}, note)]


# ── Two proposed record-keeping fixes, before and after (check-up of 29 Dec 2026) ─────
def without_watch_picks(ledger: Optional[pd.DataFrame]) -> Optional[pd.DataFrame]:
    """The ledger without the Top Picks shown as "watch" since 17 Dec 2026 (score under 75 or no uptrend),
    which were still recorded as BUY calls."""
    if ledger is None or ledger.empty or not {"composite_score", "lab_stage", "source"} <= set(ledger.columns):
        return ledger
    weak = ((pd.to_numeric(ledger["composite_score"], errors="coerce") < 75)
            | (pd.to_numeric(ledger["lab_stage"], errors="coerce") != 2))
    return ledger[~(weak & (ledger["source"] == "shadow_auto")
                    & (ledger["logged_date"].astype(str) >= HIGH_BAR_FROM))]


def before_after(ledger: Optional[pd.DataFrame], trades: Optional[pd.DataFrame], levels: Dict[str, float],
                 today: _dt.date) -> List[Dict[str, str]]:
    """What the two fixes would change, in points (₹ for every ₹100) against the average stock. Changes nothing."""
    def words(s, one, many):
        return "no results" if s["diff"] is None else f"{s['diff']:+.2f} ({s['n']} {one if s['n'] == 1 else many})"

    def december(d):
        d = _buys(d)
        return _call_windows(d[d["logged_date"].astype(str).str[:7] == "2026-12"] if len(d) else d)["w1"]
    paper = [paper_rows(trades, levels, today, evening_before=e)[0]["all"] for e in (False, True)]
    return [{"Figure": "Main's BUY calls, December, 1 week, against the average stock",
             "Now": words(december(ledger), "call", "calls"),
             "After": words(december(without_watch_picks(ledger)), "call", "calls")},
            {"Figure": "My Account paper trades, since start, against the average stock",
             "Now": words(paper[0], "trade", "trades"), "After": words(paper[1], "trade", "trades")}]


# ── Graded kv ledgers (re-buy signals, holding-guard flags) ───────────────────
def kv_ledger_rows(entries: Optional[Sequence[dict]], source: str, ret_fmt: str, avg_fmt: str,
                   horizons: Sequence[int] = (5, 20), direction: int = 1, note: str = "") -> List[Dict[str, Any]]:
    """Rows already graded after charges vs the average stock. direction -1 (guard flags): the
    flag 'made money' when the stock then fell, and it 'beats' when the stock did worse than the
    average stock (selling helped); avg % columns still show what the flagged stock did."""
    es = [e for e in (entries or []) if isinstance(e, dict)]

    def pairs(h=None):
        out = []
        for e in es:
            for hh in ([h] if h else sorted(horizons, reverse=True)):
                r, a = _f(e.get(ret_fmt.format(h=hh))), _f(e.get(avg_fmt.format(h=hh)))
                if r is not None and a is not None:
                    out.append((r, a))
                    break
        return out

    def flip(p):
        s = stats(p)
        if direction < 0 and s["n"]:
            s["win_pct"] = sum(r < 0 for r, _ in p) / len(p) * 100
            s["diff"] = -s["diff"]
            s["verdict"] = verdict(s["n"], s["diff"])
        return s
    return [_row(source, {"w1": flip(pairs(horizons[0])), "m1": flip(pairs(horizons[-1])),
                          "all": flip(pairs())}, note)]


def advice_rows(log: Optional[dict]) -> List[Dict[str, Any]]:
    """My Portfolio's add and trim / sell advice (analysis.portfolio_posture.record_advice)."""
    entries = (log or {}).get("entries") or []
    out = []
    for label, words, direction, note in (
            ("add", ("ADD",), 1, "Graded from the price when the advice first appeared."),
            ("trim or sell", ("TRIM", "SELL"), -1,
             "'Made money' if the stock then fell; it beats when the stock did worse than the average "
             "stock (selling helped).")):
        out += kv_ledger_rows([e for e in entries if e.get("advice") in words], f"Portfolio advice · {label}",
                              "ret_{h}", "avg_{h}", (5, 10, 20), direction=direction, note=note)
    return out


# ── Value curves (Lab books, real portfolios) ─────────────────────────────────
def curve_windows(series: Dict[str, float], levels: Dict[str, float]) -> Dict[str, Dict[str, Any]]:
    """{date: return-so-far level} → change over the last 5 / 20 recorded days and since the first,
    vs the average stock over the same dates. n = recorded days in the window (one 'pair')."""
    days = sorted(d for d, v in series.items() if _f(v))
    out = {}
    for k in ("w1", "m1", "all"):
        span = days if k == "all" else days[-(_CURVE_DAYS[k] + 1):]
        if len(span) < 2:
            out[k] = stats([])
            continue
        ours = (series[span[-1]] / series[span[0]] - 1) * 100
        s = stats([(ours, avg_change(levels, span[0], span[-1]))], min_n=1)
        s["n"] = len(span) - 1
        s["win_pct"] = None
        s["verdict"] = verdict(s["n"], s["diff"])
        out[k] = s
    return out


def lab_rows(daily: Optional[dict], names: Optional[Dict[str, str]] = None) -> List[Dict[str, Any]]:
    """One row per Lab book from its daily equity (after charges, before tax)."""
    levels = avg_levels(daily)
    books: Dict[str, Dict[str, float]] = {}
    for d, r in (daily or {}).items():
        for b, eq in ((r or {}).get("books") or {}).items() if isinstance(r, dict) else ():
            if _f(eq):
                books.setdefault(b, {})[d] = float(eq)
    return [_row(f"Lab app · {(names or {}).get(b, b)}", curve_windows(s, levels),
                 "n = trading days recorded")
            for b, s in sorted(books.items())]


def portfolio_holdings(portfolios_kv: Any, manual_kv: Any) -> Dict[str, List[dict]]:
    """{portfolio name: holdings}. Reads kv 'portfolios' ({name: [..]}, {name: {"holdings": [..]}}
    or [{"name", "holdings"}]); falls back to manual_portfolio_holdings as one portfolio."""
    out: Dict[str, List[dict]] = {}
    pk = portfolios_kv
    if isinstance(pk, dict):
        for name, v in pk.items():
            h = v.get("holdings") if isinstance(v, dict) else v
            if isinstance(h, list):
                out[str(name)] = h
    elif isinstance(pk, list):
        for p in pk:
            if isinstance(p, dict) and isinstance(p.get("holdings"), list):
                out[str(p.get("name") or "Portfolio")] = p["holdings"]
    if not out and isinstance(manual_kv, list) and manual_kv:
        out["My Portfolio (all holdings)"] = manual_kv
    return out


def _sym(h: dict) -> str:
    return str(h.get("ticker") or h.get("symbol") or "").upper().replace(".NS", "").replace(".BO", "").strip()


def portfolio_snapshot(holdings: Dict[str, List[dict]], prices: Dict[str, float]) -> Dict[str, dict]:
    """{name: {"value", "invested"}} at `prices` (symbol → price). A holding without a price is
    valued at its buy price, so a missing quote never reads as a loss."""
    out = {}
    for name, hs in holdings.items():
        val = inv = 0.0
        for h in hs:
            q = _f(h.get("quantity") or h.get("qty")) or 0.0
            avg = _f(h.get("avg_buy_price") or h.get("avg_price")) or 0.0
            if q <= 0:
                continue
            inv += q * avg
            val += q * (_f(prices.get(_sym(h))) or avg)
        if inv > 0:
            out[name] = {"value": round(val, 2), "invested": round(inv, 2)}
    return out


def portfolio_rows(snapshots: Optional[dict], levels: Dict[str, float]) -> List[Dict[str, Any]]:
    """snapshots: kv PORTFOLIO_VALUE_KEY {date: {name: {"value", "invested"}}}. Money added or taken
    out moves 'invested' too, so each day's gain is the change in profit over the day before's value
    (shortcut: money added mid-day counts from the next day; fine for a gain-vs-market read)."""
    names = sorted({n for r in (snapshots or {}).values() if isinstance(r, dict) for n in r})
    rows = []
    for n in names:
        pts = {d: r[n] for d, r in snapshots.items() if isinstance(r, dict) and isinstance(r.get(n), dict)}
        if not pts:
            continue
        curve, prev = {}, None
        for d in sorted(pts):   # chain each day's profit change over the day before's value
            v, inv = _f(pts[d].get("value")) or 0.0, _f(pts[d].get("invested")) or 0.0
            curve[d] = 1.0 if prev is None else curve[prev[0]] * (1 + ((v - inv) - prev[2]) / (prev[1] or 1.0))
            prev = (d, v, v - inv)
        rows.append(_row(f"Real portfolio · {n}", curve_windows(curve, levels),
                         f"Daily value tracked since {min(pts)}; n = trading days recorded"))
    return rows


def cell(s: Dict[str, Any]) -> str:
    """One window in plain words: '+1.20% vs +0.80% avg stock · Beating (n 34, 55% made money)'."""
    if not s or not s.get("n") or s.get("diff") is None:
        return "No graded results yet"
    won = f", {s['win_pct']:.0f}% made money" if s.get("win_pct") is not None else ""
    return (f"{s['avg_pct']:+.2f}% vs {s['avg_stock_pct']:+.2f}% avg stock · "
            f"{s['verdict']} (n {s['n']}{won})")


def table(rows: Sequence[Dict[str, Any]]) -> pd.DataFrame:
    """Summary frame: Source, one plain cell per window, Note."""
    return pd.DataFrame([{"Source": r["source"], **{lab: cell(r[k]) for k, lab in WINDOWS},
                          "Note": r.get("note", "")} for r in rows])


def detail(rows: Sequence[Dict[str, Any]], window: str) -> pd.DataFrame:
    """Full numbers for one window key (w1 / m1 / all)."""
    out = []
    for r in rows:
        s = r[window]
        out.append({"Source": r["source"], "Calls / trades": s["n"], "Made money %": s["win_pct"],
                    "Avg after charges %": s["avg_pct"], "Average stock %": s["avg_stock_pct"],
                    "Difference (pts)": s["diff"], "Verdict": s["verdict"]})
    return pd.DataFrame(out)
