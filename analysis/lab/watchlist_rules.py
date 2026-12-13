"""Lab watchlist buckets: dip, breakout, breakdown (bounce_watch, top_warning for research). Pure, no Streamlit.

Next-day study (13 Dec 2026, NEXT_DAY_WATCHLIST_2026-12, Nifty 500 2017-26 and top-500 2005-16, bought at the
next open): no rule beat the average stock over the next 1-3 sessions after charges. Breakouts lagged it, even
before charges. A short, sharp dip inside an uptrend in a strong stock (lab score 70+) was the steadiest small
lead before charges in both stretches, so the "dip" bucket is shown as an experimental list and tracked live.
data/next_day_odds.json holds each group's past next-day odds; odds() / odds_line() read it.
"""
from __future__ import annotations

import json
import os
from functools import lru_cache

import pandas as pd

SWING_WINDOW = 30
SWING_HALF = 2
DIP_RSI = 10          # 2-day RSI under this, in a stage-2 uptrend (fixed before the study looked at results)
DIP_MIN_SCORE = 70    # the experimental list: lab score 70+ (the study's best-evidence group)
ODDS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "next_day_odds.json")


def _rsi(c: pd.Series, n: int = 14) -> pd.Series:
    d = c.diff()
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    return 100 - 100 / (1 + up / dn.replace(0, 1e-12))


def _swings(s: pd.Series, lows: bool) -> list[int]:
    """Positions within the last SWING_WINDOW bars that are the extreme of +-2 bars."""
    n = len(s)
    out = []
    for i in range(max(SWING_HALF, n - SWING_WINDOW), n - SWING_HALF):
        win = s.iloc[i - SWING_HALF:i + SWING_HALF + 1]
        if s.iloc[i] == (win.min() if lows else win.max()) and (not out or out[-1] != i - 1):
            out.append(i)  # skip the 2nd bar of a flat bottom/top
    return out


def _divergence(df: pd.DataFrame, lows: bool) -> str | None:
    if len(df) < 40:
        return None
    price = df["Low" if lows else "High"]
    rsi = _rsi(df["Close"])
    sw = _swings(price, lows)
    if len(sw) < 2:
        return None
    a, b = sw[-2], sw[-1]
    pa, pb, ra, rb = price.iloc[a], price.iloc[b], rsi.iloc[a], rsi.iloc[b]
    if lows and pb < pa and rb > ra:
        return f"Price made a lower low ₹{pb:,.0f} vs ₹{pa:,.0f} but RSI rose {ra:.0f} → {rb:.0f}"
    if not lows and pb > pa and rb < ra:
        return f"Price made a higher high ₹{pb:,.0f} vs ₹{pa:,.0f} but RSI fell {ra:.0f} → {rb:.0f}"
    return None


# Shown in the app and logged by the daily job. bounce_watch / top_warning lost or told nothing in the
# 10-year replay (11 Dec 2026), so they stay available for research only (include_unproven=True).
LIVE_BUCKETS = ("dip", "breakout", "breakdown")


@lru_cache(maxsize=1)
def _odds() -> dict:
    try:
        with open(ODDS_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def odds_group(bucket: str, total) -> str | None:
    """The study group a watchlist stock belongs to: dip_85 / dip_70 / dip_lt70 / breakout, else None."""
    if bucket == "breakout":
        return "breakout"
    if bucket != "dip":
        return None
    t = float(total or 0)
    return "dip_85" if t >= 85 else "dip_70" if t >= DIP_MIN_SCORE else "dip_lt70"


def odds(bucket: str, total) -> dict | None:
    """Past next-day numbers for stocks like this (2017-26 weekly replay), or None."""
    g = odds_group(bucket, total)
    return (_odds().get("groups") or {}).get(g) if g else None


def odds_line(bucket: str, total) -> str | None:
    """One plain sentence: how often stocks like this were up the next day, and by how much vs the average stock."""
    o = odds(bucket, total)
    if not o:
        return None
    # out of 100, not 10: 46 vs 42 would round to "5 vs 4" and look bigger than it is
    return (f"In the past, stocks like this were up the next day {o['up_pct']:.0f} times out of 100 "
            f"(the average stock: {o['avg_up_pct']:.0f}), "
            f"on average {o['lead1_net']:+.2f}% vs the average stock after charges "
            f"({o['lead1_gross']:+.2f}% before). +3% days {o['up3_pct']:.0f}%, -3% days {o['down3_pct']:.0f}%.")


def classify(df: pd.DataFrame, score: dict, include_unproven: bool = False) -> list[dict]:
    out: list[dict] = []
    if df is None or "Close" not in df or len(df) < 22:
        return out
    df = df[df["Close"].notna()]
    c = df["Close"]
    h = df["High"] if "High" in df else c
    lo = df["Low"] if "Low" in df else c
    v = df["Volume"].fillna(0) if "Volume" in df else pd.Series(0.0, index=df.index)
    price, prev = c.iloc[-1], c.iloc[-2]
    avg20, avg50 = v.iloc[-21:-1].mean(), v.iloc[-51:-1].mean()
    vx20 = v.iloc[-1] / avg20 if avg20 > 0 else 0.0
    vx50 = v.iloc[-1] / avg50 if avg50 > 0 else 0.0
    stage, action = score.get("stage"), score.get("action")

    # dip: a sharp 2-day fall inside an uptrend (the next-day study's best evidence)
    r2 = _rsi(c, 2).iloc[-1]
    if stage == 2 and pd.notna(r2) and r2 < DIP_RSI:
        out.append({"bucket": "dip", "rsi2": round(float(r2), 1),
                    "reason": f"Sharp 2-day dip (2-day RSI {r2:.0f}, under {DIP_RSI}) while still in an uptrend: "
                              f"closed ₹{price:,.0f}, {(price / prev - 1) * 100:+.1f}% today"})

    # breakout
    rng = h.iloc[-1] - lo.iloc[-1]
    top_of_range = rng <= 0 or (price - lo.iloc[-1]) / rng >= 0.6
    hi20 = c.iloc[-21:-1].max()
    hi250 = h.iloc[-251:-1].max()
    level = None
    if price > hi20 and prev <= hi20:
        level = (hi20, "20-day high")
    elif len(df) >= 251 and price > hi250 and prev <= hi250:
        level = (hi250, "52-week high")
    if level and stage == 2 and top_of_range and (vx50 >= 1.5 or vx20 >= 1.3):
        out.append({"bucket": "breakout",
                    "reason": f"Closed ₹{price:,.0f} above its {level[1]} ₹{level[0]:,.0f} "
                              f"on {max(vx50, vx20):.1f}× normal volume"})

    # breakdown
    if action in ("AVOID", "SELL"):
        lo10 = lo.iloc[-11:-1].min()
        if price < lo10 and prev >= lo10 and vx20 >= 1.2:
            out.append({"bucket": "breakdown",
                        "reason": f"Breaking now: closed ₹{price:,.0f} below its 10-day low ₹{lo10:,.0f} "
                                  f"on {vx20:.1f}× normal volume"})
        elif stage == 4:
            out.append({"bucket": "breakdown",
                        "reason": f"Stage 4 downtrend with a weak score ({score.get('total', 0):.0f}/100)"})

    if include_unproven:
        for lows, bucket in ((True, "bounce_watch"), (False, "top_warning")):
            r = _divergence(df.assign(High=h, Low=lo), lows)
            if r:
                out.append({"bucket": bucket, "reason": r})
    return out
