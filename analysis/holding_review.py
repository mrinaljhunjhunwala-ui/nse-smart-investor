"""analysis/holding_review.py — the "Keep or review" read of each holding (pure, no Streamlit).

One plain-words line per holding from three things the app already has: the composite trend score
(0-90) and its posture, the sector-aware fundamentals quality score (0-100; banks / NBFCs / insurers
without ROCE, analysis/portfolio_fundamentals.py), and any holding-alert flag or bad news. It is the
app's model output, not advice. Weekly snapshots are graded after ~1 and ~3 months (21 / 63
sessions) against the average stock, to check whether "review" names really did worse than "keep".
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

KEEP, WATCH, REVIEW = "Strong — keep", "Mixed — watch", "Weak on trend and fundamentals — review"
TREND_STRONG, TREND_WEAK = 65.0, 40.0      # same bands as the posture cards on My Portfolio
QUALITY_GOOD, QUALITY_WEAK = 60.0, 40.0
CONCENTRATION_PCT = 25.0
GRADE_HORIZONS = (21, 63)                  # ~1 and ~3 months of sessions
WEEKLY_KEY = "holding_review_weekly"


def review_label(score: Optional[float], quality: Optional[float], flagged: bool = False) -> str:
    """KEEP when the trend is strong, fundamentals not weak and nothing flagged; REVIEW when the trend
    is weak and fundamentals are weak too (or a holding alert fired); WATCH otherwise."""
    trend_weak = score is not None and score < TREND_WEAK
    fund_weak = quality is not None and quality < QUALITY_WEAK
    if trend_weak and (fund_weak or flagged):
        return REVIEW
    if score is not None and score >= TREND_STRONG and not fund_weak and not flagged:
        return KEEP
    return WATCH


def build_rows(holdings: List[Dict[str, Any]], quality: Dict[str, Optional[float]],
               flags: Dict[str, str]) -> List[Dict[str, Any]]:
    """holdings: [{symbol, value, pnl_pct, score, posture, price}]. Returns rows with weight %,
    fundamentals quality, flag and the plain-words line, biggest weight first."""
    total = sum(float(h.get("value") or 0) for h in holdings) or 0.0
    out = []
    for h in holdings:
        sym = h["symbol"]
        q = quality.get(sym)
        out.append({**h, "weight": round(float(h.get("value") or 0) / total * 100, 1) if total else None,
                    "quality": q, "flag": flags.get(sym, ""),
                    "line": review_label(h.get("score"), q, bool(flags.get(sym)))})
    return sorted(out, key=lambda r: -(r["weight"] or 0))


def concentration_warnings(rows: List[Dict[str, Any]]) -> List[str]:
    return [f"{r['symbol']} is {r['weight']:.0f}% of this portfolio (over {CONCENTRATION_PCT:.0f}%): "
            "one bad patch in this stock moves the whole portfolio."
            for r in rows if (r.get("weight") or 0) > CONCENTRATION_PCT]


LINE_PCT = 8.0          # "line to act": this far under the highest close since the stock was bought


def trailing_line(closes, since: str) -> Optional[tuple]:
    """(highest close since `since`, the line LINE_PCT under it) from daily closes (date index);
    None without closes on or after `since`."""
    import pandas as pd
    if closes is None or len(closes) == 0:
        return None
    idx = pd.to_datetime(closes.index)
    c = pd.Series(list(closes.values), index=(idx.tz_localize(None) if idx.tz is not None else idx)).dropna()
    c = c[c.index >= pd.Timestamp(since or "1900-01-01")]
    if c.empty:
        return None
    peak = float(c.max())
    return round(peak, 2), round(peak * (1 - LINE_PCT / 100), 2)


def replacements(scored: Dict[str, Dict[str, Any]], held: set, sector: Optional[str],
                 n: int = 3) -> List[str]:
    """Up to n of today's stocks that clear the buy bar (score 75+ and an uptrend), not held,
    other sectors first, highest score first. scored: {ticker: score dict} from the scan."""
    from analysis.high_bar import high_bar_reason
    ok = [(str(t).replace(".NS", ""), d) for t, d in (scored or {}).items() if isinstance(d, dict)
          and high_bar_reason(d.get("score"), d.get("lab_stage"), d.get("worst_drop_3d")) is None]
    ok = [(s, d) for s, d in ok if s not in held]
    ok.sort(key=lambda x: (bool(sector) and x[1].get("sector") == sector, -float(x[1].get("score") or 0)))
    return [s for s, _ in ok[:n]]


# ── Long-term portfolios (Papa): business quality, dividend and the long-run trend ───────────────
LT_KEEP, LT_WATCH, LT_REVIEW = ("Sound business — keep", "Mixed — watch",
                                "Weak business and long-run trend — review")
DIV_DECENT = 2.0        # % dividend yield


def long_term_label(quality: Optional[float], div_yield: Optional[float], above_200d: Optional[bool],
                    ret_1y: Optional[float], flagged: bool = False) -> str:
    """No sell pressure from a low momentum score: REVIEW only when the business looks weak AND the
    long-run trend is broken (under its 200-day average, or down 20%+ over a year), or the business
    looks weak and a holding alert fired. KEEP when the business is sound (or pays a decent dividend
    without weak numbers) and the long-run trend is not broken."""
    fund_weak = quality is not None and quality < QUALITY_WEAK
    trend_broken = above_200d is False or (ret_1y is not None and ret_1y <= -20)
    if fund_weak and (trend_broken or flagged):
        return LT_REVIEW
    sound = (quality is not None and quality >= QUALITY_GOOD) or \
        (div_yield is not None and div_yield >= DIV_DECENT and not fund_weak)
    if sound and not trend_broken and not flagged:
        return LT_KEEP
    return LT_WATCH


def long_run_trend(closes) -> tuple:
    """(above its 200-day average?, 1-year return %) from daily closes; Nones when too short."""
    if closes is None or len(closes) < 200:
        return None, None
    c = [float(v) for v in closes.values if v == v]
    above = c[-1] > sum(c[-200:]) / 200
    ret = (c[-1] / c[-250] - 1) * 100 if len(c) >= 250 and c[-250] > 0 else None
    return above, (round(ret, 1) if ret is not None else None)


def long_term_ideas(fund: Dict[str, Dict[str, Any]], scored: Dict[str, Dict[str, Any]], held: set,
                    n: int = 3) -> Dict[str, List[tuple]]:
    """Two lists of (symbol, plain reason) from the weekly company-numbers cache (lab_fundamentals):
    "dividend": decent yield, profit and sales growing, reasonable valuation;
    "growth": strong sales and profit growth, sound balance sheet, reasonable valuation, uptrend."""
    def g(d, k):
        v = d.get(k)
        return float(v) if isinstance(v, (int, float)) else None
    div, gro = [], []
    for t, d in (fund or {}).items():
        s = str(t).replace(".NS", "")
        if s in held or not isinstance(d, dict):
            continue
        dy, pe, pb = g(d, "dy"), g(d, "pe"), g(d, "pb")
        sales, prof, de = g(d, "sales_yoy"), g(d, "np_yoy"), g(d, "de")
        fin = bool(d.get("financial"))
        cheap = (pb is not None and pb <= 3) if fin else (pe is not None and 0 < pe <= 30)
        if dy and dy >= DIV_DECENT and cheap and (fin or ((prof or 0) > 0 and (sales or 0) > 0)):
            why = f"yield {dy:.1f}%" + (f", profit {prof:+.0f}%" if prof is not None else "") + \
                (f", P/B {pb:.1f}" if fin else f", P/E {pe:.0f}")
            div.append((dy, s, why))
        stage = (scored.get(t) or scored.get(f"{s}.NS") or {}).get("lab_stage")
        if (not fin and sales is not None and prof is not None and sales >= 15 and prof >= 15
                and de is not None and de <= 1 and pe is not None and 0 < pe <= 60 and stage == 2):
            gro.append((prof, s, f"sales {sales:+.0f}%, profit {prof:+.0f}%, debt/equity {de:.1f}, "
                                 f"P/E {pe:.0f}, in an uptrend"))
    return {"dividend": [(s, w) for _, s, w in sorted(div, reverse=True)[:n]],
            "growth": [(s, w) for _, s, w in sorted(gro, reverse=True)[:n]]}
