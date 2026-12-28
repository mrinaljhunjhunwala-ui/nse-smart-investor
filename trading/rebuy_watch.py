"""Re-buy watch: paper BUYs that closed at their stop, watched for a recovery (owner, 21 Dec 2026).

A stock stays on the watch for WATCH_SESSIONS trading days after the stop. When it is RECOVER_PCT
off its lowest close since the stop AND back in an uptrend (lab trend stage 2), the Market Alerts
job records one plain-words signal for the Paper Trades table (no Telegram, owner 21 Dec 2026): why
it fell, why it is rising, today's score, and BUY / WAIT by the main-app high bar.
Every signal goes into a ledger and is graded 5/10/20 sessions later, after
charges and against the average stock, so we can learn whether re-buying after a stop pays.
Closed trades are not changed here. Pure module: no Streamlit; data sources are injectable for tests.
"""
from __future__ import annotations

import datetime as _dt
import logging
import re
from typing import Callable, Optional

import pandas as pd

from analysis.high_bar import high_bar_reason
from analysis.verdict_ledger import ROUND_TRIP_COST_PCT

_log = logging.getLogger(__name__)

WATCH_KEY = "rebuy_watch"
LEDGER_KEY = "rebuy_ledger"
WATCH_SESSIONS = 30
RECOVER_PCT = 8.0
HORIZONS = (5, 10, 20)
_STOP_WORDS = ("stop-loss hit", "gapped below stop")


def is_stop_exit(reason) -> bool:
    r = str(reason or "").lower()
    return any(w in r for w in _STOP_WORDS)


def _closed_stops(store, since: str) -> list:
    """Closed paper BUYs that hit their stop on or after `since` (YYYY-MM-DD), newest first."""
    out = []
    for acct in store.list_accounts() or []:
        df = store.load_by_account(acct)
        if df is None or df.empty:
            continue
        for r in df.to_dict("records"):
            if (str(r.get("status")) == "CLOSED" and str(r.get("action", "BUY")).upper() == "BUY"
                    and is_stop_exit(r.get("exit_reason")) and str(r.get("exit_time") or "")[:10] >= since):
                out.append(r)
    return sorted(out, key=lambda r: str(r.get("exit_time")), reverse=True)


def real_exit(r: dict) -> float:
    """The real stop-out fill: losses over 8% were booked at -8% on 21 Dec 2026 with the real
    fill kept in exit_reason as 'actual fill was ₹...'; otherwise exit_price."""
    m = re.search(r"actual fill was ₹\s*([\d,]+(?:\.\d+)?)", str(r.get("exit_reason") or ""))
    return float(m.group(1).replace(",", "")) if m else float(r["exit_price"])


def sync_watch(store, today: str) -> dict:
    """Add new stop-outs to the watch (newest stop per ticker wins) and drop expired ones."""
    watch = store.kv_get(WATCH_KEY, {}) or {}
    since = (_dt.date.fromisoformat(today) - _dt.timedelta(days=int(WATCH_SESSIONS * 1.5))).isoformat()
    for r in _closed_stops(store, since):
        tk, day = str(r["ticker"]), str(r["exit_time"])[:10]
        if tk in watch and watch[tk]["exit_date"] >= day:
            continue
        ex = real_exit(r)
        watch[tk] = {"exit_price": ex, "exit_date": day, "entry_price": float(r.get("price") or 0),
                     "trade_id": int(r["id"]), "low": ex, "alerted": False}
    return {t: w for t, w in watch.items() if w["exit_date"] >= since}


def _bars_since(bars: pd.DataFrame, day: str) -> pd.DataFrame:
    idx = pd.to_datetime(bars.index)
    idx = idx.tz_localize(None) if idx.tz is not None else idx
    return bars[idx.strftime("%Y-%m-%d") >= day]


def _stage(close: pd.Series) -> Optional[int]:
    from analysis.lab.score100 import _trend_stage
    close = close.dropna()
    return int(_trend_stage(close)[1]) if len(close) >= 60 else None


def why_it_fell(w: dict, bars: pd.DataFrame, nifty_pct: Optional[float], headlines: list) -> str:
    """Plain words: how big the drop was, gap or slow slide, the market that day, any headline."""
    bits = []
    if w.get("entry_price"):
        drop = abs(w["exit_price"] / w["entry_price"] - 1) * 100
        bits.append(f"It fell {drop:.1f}% from your ₹{w['entry_price']:,.2f} buy")
    day = _bars_since(bars, w["exit_date"])
    before = bars[bars.index < day.index[0]] if not day.empty else bars.iloc[0:0]
    if not day.empty and not before.empty:
        prev, op = float(before["Close"].iloc[-1]), float(day["Open"].iloc[0])
        bits.append("it opened with a sudden gap down that day" if op < prev * 0.98
                    else "it slid slowly, not in one sudden drop")
    if nifty_pct is not None:
        bits.append(f"the whole market (Nifty) moved {nifty_pct:+.1f}% that day"
                    + (", so it was partly a market-wide fall" if nifty_pct <= -1 else ", so it was mostly this stock"))
    text = "; ".join(bits) + "." if bits else "No price detail for that day."
    if headlines:
        text += f" News around then: “{headlines[0]}”."
    return text


def _signal_text(tk: str, w: dict, price: float, why_fell: str, cs) -> tuple:
    """(message, word): one Telegram message in plain words, and BUY or WAIT."""
    name = tk.replace(".NS", "")
    up = (price / w["low"] - 1) * 100
    score = getattr(cs, "score", None)
    stage = getattr(cs, "lab_stage", None)
    reason = high_bar_reason(score, stage, getattr(cs, "worst_drop_3d", None))
    word = "WAIT" if reason else "BUY"
    lines = [
        f"{name} is recovering after your paper stop",
        f"Stopped out {w['exit_date']} at ₹{w['exit_price']:,.2f} · "
        f"lowest close since ₹{w['low']:,.2f} · now ₹{price:,.2f}",
        f"<b>Why it fell:</b> {why_fell}",
        f"<b>Why it is rising:</b> it is {up:.1f}% off its low and back in an uptrend "
        "(price above a rising long-term average).",
        f"<b>Today's score:</b> {score:.0f}/90 · {getattr(cs, 'action', '?')}" if score is not None
        else "<b>Today's score:</b> not available",
        f"<b>{word}</b> — " + (reason + ", so wait." if reason
                               else "it clears the app's buy bar (score 75+ and an uptrend). Use a stop."),
        "Model output, not a guarantee.",
    ]
    return "\n".join(lines), word


def _avg_stock_pct(store, d0: str, d1: str) -> Optional[float]:
    """Equal-weight average stock move from d0's close to d1's close (daily_scores table)."""
    try:
        with store._get_conn() as conn:
            df = store.read_sql_df(store._q(
                "SELECT a.close_price AS c0, b.close_price AS c1 FROM daily_scores a JOIN daily_scores b "
                "ON a.ticker = b.ticker WHERE a.logged_date = ? AND b.logged_date = ?"), conn, params=(d0, d1))
        df = df[(df["c0"] > 0) & (df["c1"] > 0)]
        return round(float((df["c1"] / df["c0"] - 1).mean() * 100), 2) if len(df) else None
    except Exception as e:
        _log.debug("rebuy: average stock %s→%s unavailable: %s", d0, d1, e)
        return None


def grade_ledger(ledger: list, bars_fn: Callable, avg_fn: Callable) -> list:
    """Fill r{n} (stock % after charges) and avg{n} (average stock %) once n sessions have passed."""
    for row in ledger:
        if all(f"r{n}" in row for n in HORIZONS):
            continue
        try:
            after = _bars_since(bars_fn(row["ticker"]), row["date"])["Close"].dropna()
        except Exception:
            continue
        for n in HORIZONS:
            if f"r{n}" not in row and len(after) > n:
                d1 = pd.to_datetime(after.index[n]).strftime("%Y-%m-%d")
                row[f"r{n}"] = round((float(after.iloc[n]) / float(after.iloc[0]) - 1) * 100 - ROUND_TRIP_COST_PCT, 2)
                row[f"avg{n}"] = avg_fn(row["date"], d1)
    return ledger


def run(store, today: str, bars_fn: Callable, score_fn: Callable,
        news_fn: Callable = lambda tk: [], nifty_fn: Callable = lambda day: None) -> int:
    """One pass for the Market Alerts job. Returns new signals recorded (shown on Paper Trades)."""
    watch = sync_watch(store, today)
    ledger = store.kv_get(LEDGER_KEY, []) or []
    sent = 0
    for tk, w in watch.items():
        try:
            bars = bars_fn(tk)
            after = _bars_since(bars, w["exit_date"])
            if after.empty:
                continue
            w["low"] = round(min(w["low"], float(after["Close"].min())), 2)
            price = float(after["Close"].iloc[-1])
            cs = score_fn(tk)
            w["now"], w["score"] = round(price, 2), getattr(cs, "score", None)
            if w["alerted"] or price < w["low"] * (1 + RECOVER_PCT / 100) or _stage(bars["Close"]) != 2:
                continue
            msg, word = _signal_text(tk, w, price, why_it_fell(w, bars, nifty_fn(w["exit_date"]), news_fn(tk)), cs)
            w.update(alerted=True, signal=word, why=re.sub(r"<[^>]+>", "", msg))
            sent += 1
            ledger.append({"ticker": tk, "date": pd.to_datetime(after.index[-1]).strftime("%Y-%m-%d"),
                           "price": price, "exit_price": w["exit_price"], "low": w["low"],
                           "score": getattr(cs, "score", None), "word": word})
        except Exception as e:
            _log.warning("rebuy: %s skipped: %s", tk, e)
    grade_ledger(ledger, bars_fn, lambda d0, d1: _avg_stock_pct(store, d0, d1))
    store.kv_set(WATCH_KEY, watch)
    store.kv_set(LEDGER_KEY, ledger)
    return sent
