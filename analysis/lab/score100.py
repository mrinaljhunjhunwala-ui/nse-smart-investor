"""Experimental 0-100 stock score for the "lab" app (five parts x 20 points).

Pure module: no Streamlit. Uses only rows up to the last one, so a replay can
call it on truncated history without lookahead.
"""
from __future__ import annotations

import math

import numpy as np
import pandas as pd

# Cut-offs from the 10-year replay (11 Dec 2026): the edge sits in roughly the top 5-8% of scores.
STRONG_BUY_MIN = 88
BUY_MIN = 85
WATCH_MIN = 70
AVOID_MIN = 40
MIN_BARS = 60
NEUTRAL = 10.0
ACTIONS = ["SELL", "AVOID", "WATCH", "BUY", "STRONG BUY"]


def _lin(x: float, lo: float, hi: float, pts: float) -> float:
    """Map x linearly from lo (0 points) to hi (pts points), clamped."""
    if hi == lo:
        return pts if x >= hi else 0.0
    return float(min(max((x - lo) / (hi - lo), 0.0), 1.0) * pts)


def _weighted_return(c: pd.Series, lookbacks, weights) -> float | None:
    c = c.dropna()
    tot, wsum = 0.0, 0.0
    for lb, w in zip(lookbacks, weights):
        if len(c) > lb and c.iloc[-1 - lb] > 0:
            tot += w * (c.iloc[-1] / c.iloc[-1 - lb] - 1)
            wsum += w
    return tot / wsum if wsum else None


def cross_sectional_rs(closes: dict[str, pd.Series], lookbacks=(63, 126, 252),
                       weights=(0.4, 0.3, 0.3)) -> dict[str, float]:
    """Percentile rank (0-100) of each ticker's weighted return at its last bar."""
    rets = {t: r for t, s in closes.items()
            if s is not None and (r := _weighted_return(s, lookbacks, weights)) is not None}
    if not rets:
        return {}
    ranks = pd.Series(rets).rank(pct=True) * 100
    return {t: float(v) for t, v in ranks.items()}


MIN_INDUSTRY = 5
_NO_GROUP = ("", "Other", None)


def smooth_trend(c: pd.Series, n: int = 126) -> float | None:
    """Steady-rise ingredient of the 13 Dec 2026 face-off's third score: sign(slope) x R² of a straight
    line through the last n closes' logs (1 = a perfectly even climb, -1 = an even fall). None if fewer
    than n usable closes. Uses only the rows given, so no look-ahead."""
    y = np.log(pd.to_numeric(c, errors="coerce").dropna().to_numpy(dtype=float)[-n:])
    if len(y) < n or not np.isfinite(y).all():
        return None
    x = np.arange(n) - (n - 1) / 2
    yc = y - y.mean()
    sxy, den = float(x @ yc), float((x @ x) * (yc @ yc))
    return float(np.sign(sxy) * sxy ** 2 / den) if den > 0 else None


def steady_rise_scores(smooth: dict[str, float | None]) -> dict[str, float]:
    """The third score: each stock's smooth_trend as a percentile (0-100) among the stocks given that day
    (the face-off ranked Nifty 500 members)."""
    vals = pd.Series({t: v for t, v in smooth.items() if v is not None}, dtype=float)
    return {} if vals.empty else {t: float(v) for t, v in (vals.rank(pct=True) * 100).items()}


def climb_per_swing(c: pd.Series) -> float | None:
    """Ingredient of the 28 Dec 2026 picking test's new method: the 6-month plus the 12-month rise (log), both
    ending 21 sessions ago, divided by the last year's daily swing (std of 252 log returns). None without 253
    usable closes or with no movement. Uses only the rows given, so no look-ahead."""
    y = np.log(pd.to_numeric(c, errors="coerce").dropna().to_numpy(dtype=float)[-253:])
    if len(y) < 253 or not np.isfinite(y).all():
        return None
    swing = float(np.diff(y).std(ddof=1))
    return float((2 * y[-22] - y[-148] - y[-253]) / swing) if swing > 1e-9 else None


def percentile_scores(raw: dict[str, float | None]) -> dict[str, float]:
    """Each stock's raw number as a percentile (0-100) among the stocks given that day."""
    return steady_rise_scores(raw)


def sector_rs(closes: dict[str, pd.Series], sectors: dict[str, str], lookbacks=(63, 126, 252),
              weights=(0.4, 0.3, 0.3), min_members: int = MIN_INDUSTRY) -> dict[str, float]:
    """0-100 industry term per ticker, for score_stock_100(sector_rs_pct=...).

    Half "leader in its industry": the stock's percentile of weighted return among its
    industry peers. Half "industry in favour": the industry's median weighted return,
    ranked across industries. Same returns as cross_sectional_rs, last bar only, so no
    lookahead. Industries with fewer than min_members scored stocks, and stocks with no
    known industry ("Other"), get no value: their score then uses market RS alone.
    """
    rets = pd.Series({t: r for t, s in closes.items() if s is not None
                      and sectors.get(t) not in _NO_GROUP
                      and (r := _weighted_return(s, lookbacks, weights)) is not None}, dtype=float)
    if rets.empty:
        return {}
    grp = pd.Series({t: sectors[t] for t in rets.index})
    keep = grp.groupby(grp).transform("size") >= min_members
    rets, grp = rets[keep], grp[keep]
    if rets.empty:
        return {}
    within = rets.groupby(grp).rank(pct=True) * 100
    group = rets.groupby(grp).median().rank(pct=True) * 100
    return {t: float((within[t] + group[grp[t]]) / 2) for t in rets.index}


def _trend_stage(c: pd.Series) -> tuple[float, int, list[str]]:
    n = len(c)
    w = min(200, n - 21)  # shortcut: <221 bars uses a shorter "long" average; fine for a lab score
    ma = c.rolling(w).mean()
    ma_now, ma_then = ma.iloc[-1], ma.iloc[-21]
    price = c.iloc[-1]
    rising = ma_now > ma_then
    if price > ma_now and rising:
        stage, base = 2, 12.0
    elif price < ma_now and not rising:
        stage, base = 4, 0.0
    elif price >= ma_now:
        stage, base = 3, 5.0
    else:
        stage, base = 1, 6.0
    reasons = [f"Stage {stage}: price {'above' if price > ma_now else 'below'} its {w}-day average, "
               f"which is {'rising' if rising else 'falling'}"]
    ma50 = c.rolling(min(50, n)).mean().iloc[-1]
    ma150 = c.rolling(min(150, n)).mean().iloc[-1]
    extra = 0.0
    if ma50 > ma150 > ma_now:
        extra += 4
        reasons.append("Averages stacked up (50 > 150 > 200 day)")
    if price > ma50:
        extra += 2
    if ma_then > 0 and (ma_now / ma_then - 1) > 0.01:
        extra += 2
    pts = base + extra if stage != 4 else min(base + extra, 2.0)
    return min(pts, 20.0), stage, reasons


def _high_tight(df: pd.DataFrame) -> tuple[float, list[str]]:
    c, h, lo = df["Close"], df["High"], df["Low"]
    hi52, lo52 = h.iloc[-252:].max(), lo.iloc[-252:].min()
    price = c.iloc[-1]
    dist = 1 - price / hi52 if hi52 > 0 else 1.0
    pts = 10.0 if dist <= 0.05 else _lin(-dist, -0.25, -0.05, 10.0)
    above_low = price / lo52 - 1 if lo52 > 0 else 0.0
    pts += _lin(above_low, 0.0, 0.30, 5.0)
    rng = (h - lo).abs()
    recent, prior = rng.iloc[-15:].mean(), rng.iloc[-65:-15].mean()
    if prior > 0 and not math.isnan(prior):
        pts += _lin(-(recent / prior), -1.2, -0.7, 5.0)
    else:
        pts += 2.5
    reasons = [f"{dist * 100:.0f}% below its 52-week high, {above_low * 100:.0f}% above its 52-week low"]
    return min(pts, 20.0), reasons


def _volume(df: pd.DataFrame) -> tuple[float | None, list[str]]:
    if "Volume" not in df or df["Volume"].fillna(0).iloc[-50:].sum() <= 0:
        return None, ["No volume data, volume part neutral"]
    c, v = df["Close"], df["Volume"].fillna(0)
    chg = c.diff()
    last = slice(-50, None)
    up, down = v[last][chg[last] > 0].sum(), v[last][chg[last] < 0].sum()
    ratio = up / down if down > 0 else 2.0
    pts = _lin(ratio, 0.7, 1.5, 10.0)
    obv = (np.sign(chg.fillna(0)) * v).cumsum()
    avg = v.iloc[-20:].mean()
    obv_slope = (obv.iloc[-1] - obv.iloc[-21]) / (avg * 20) if avg > 0 and len(obv) > 20 else 0.0
    pts += _lin(obv_slope, -0.5, 0.5, 6.0)
    if "Delivery_Pct" in df and df["Delivery_Pct"].iloc[-20:].notna().any():
        pts += _lin(float(df["Delivery_Pct"].iloc[-20:].mean()), 30.0, 60.0, 4.0)
    else:
        pts += 2.0
    return min(pts, 20.0), [f"Up-day volume is {ratio:.1f}x down-day volume (50 days)"]


def _momentum(c: pd.Series) -> tuple[float, list[str]]:
    logr = np.log(c / c.shift(1)).dropna()
    zs, ws = 0.0, 0.0
    for lb, w in ((20, 0.3), (60, 0.4), (120, 0.3)):
        if len(c) > lb:
            sd = logr.iloc[-lb:].std() * math.sqrt(lb)
            ret = math.log(c.iloc[-1] / c.iloc[-1 - lb])
            if sd > 0:
                zs += w * ret / sd
                ws += w
            elif ret != 0:
                zs += w * math.copysign(3.0, ret)
                ws += w
    z = zs / ws if ws else 0.0
    return 10.0 + 10.0 * math.tanh(z / 1.5), [f"Risk-adjusted momentum {z:+.1f}"]


def _action(total: float, stage: int, cap: str | None = None) -> str:
    if total >= STRONG_BUY_MIN:
        a = "STRONG BUY"
    elif total >= BUY_MIN:
        a = "BUY"
    elif total >= WATCH_MIN:
        a = "WATCH"
    elif total >= AVOID_MIN:
        a = "AVOID"
    else:
        a = "SELL"
    caps = [cap] if cap else []
    if stage != 2:
        caps.append("WATCH")  # BUY only in stage 2
    if stage == 4:
        caps.append("AVOID")
    for c in caps:
        if ACTIONS.index(a) > ACTIONS.index(c):
            a = c
    return a


def score_stock_100(df: pd.DataFrame, rs_pct: float | None = None,
                    sector_rs_pct: float | None = None) -> dict:
    parts = {k: NEUTRAL for k in ("trend_stage", "rel_strength", "high_tight", "volume", "momentum")}
    reasons: list[str] = []
    computed = 0
    # rel_strength (20 pts) = 75% market RS percentile + 25% industry term (sector_rs: half
    # within-industry rank, half industry-group rank), i.e. ~15 + 2.5 + 2.5 pts. Either input
    # missing -> the other alone carries the full 20.
    rs_vals = [(v, w) for v, w in ((rs_pct, 0.75), (sector_rs_pct, 0.25)) if v is not None and not pd.isna(v)]
    if rs_vals:
        rs = sum(v * w for v, w in rs_vals) / sum(w for _, w in rs_vals)
        parts["rel_strength"] = _lin(rs, 0.0, 100.0, 20.0)
        ind = "" if sector_rs_pct is None or pd.isna(sector_rs_pct) else \
            f" (its industry strength {sector_rs_pct:.0f}/100 counted in)"
        reasons.append(f"Relative strength beats {rs:.0f}% of stocks{ind}")
        computed += 1

    ok = df is not None and "Close" in df and len(df["Close"].dropna()) >= MIN_BARS
    if not ok:
        total = round(sum(parts.values()), 1)
        reasons.append(f"Under {MIN_BARS} days of price history, score is limited")
        return {"total": total, "parts": parts, "stage": 1, "action": _action(total, 1, "WATCH"),
                "reasons": reasons, "coverage": computed / 5}

    df = df[df["Close"].notna()].copy()
    for col in ("High", "Low"):
        if col not in df:
            df[col] = df["Close"]
        df[col] = df[col].fillna(df["Close"])
    c = df["Close"].astype(float)

    parts["trend_stage"], stage, r = _trend_stage(c)
    reasons += r
    parts["high_tight"], r = _high_tight(df)
    reasons += r
    parts["momentum"], r = _momentum(c)
    reasons += r
    computed += 3
    vol_pts, r = _volume(df)
    reasons += r
    if vol_pts is not None:
        parts["volume"] = vol_pts
        computed += 1

    parts = {k: round(v, 1) for k, v in parts.items()}
    total = round(sum(parts.values()), 1)
    return {"total": total, "parts": parts, "stage": stage, "action": _action(total, stage),
            "reasons": reasons, "coverage": computed / 5}
