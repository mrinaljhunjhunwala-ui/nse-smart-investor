"""
analysis/portfolio_fundamentals.py — Portfolio fundamental-quality wrapper.

Thin adapter over analysis/fundamentals/ — the established, provider-agnostic,
sector-aware fundamentals engine (single source of truth, unit-tested). This
module exists ONLY to preserve the dict-based public API consumed by
dashboard/pages/06_my_portfolio.py, so that page needs zero changes.

DO NOT add provider / fetching logic here. All fetching and metric computation
is delegated to FundamentalsService + analysis.fundamentals.analytics. The
previous version of this file re-implemented its own data fetching and ratio
math independently, which risked two engines returning different answers for
the same ticker.

Unit note — the analytics functions already return:
  • PERCENT for ROE, ROCE and the CAGRs   (e.g. 18.0 means 18 %)
  • a plain ratio ("x") for Debt/Equity    (e.g. 0.45)
so this wrapper performs NO unit conversion. (A common mistake is to ×100 the
ROE/ROCE here — that double-counts, because the engine already scaled them.)
"""
from __future__ import annotations

import logging
from typing import Dict, List, Optional

_log = logging.getLogger("analysis.portfolio_fundamentals")


def _val(ar) -> Optional[float]:
    """Numeric value of an AnalyticResult, or None when the metric is unavailable.

    The engine never substitutes 0 for missing data — it sets available=False and
    value=None — so we surface None rather than a misleading zero.
    """
    try:
        if getattr(ar, "available", False) and ar.value is not None:
            return float(ar.value)
    except Exception as e:
        # Shouldn't normally happen (would mean ar.value isn't float-convertible) —
        # log at debug level so it's traceable instead of silently disappearing.
        _log.debug("_val() could not coerce AnalyticResult value to float: %s: %s",
                   type(e).__name__, e)
    return None


def fetch_fundamentals(ticker: str) -> Dict:
    """
    Fundamentals for a single ticker, delegated to the canonical engine.

    Returns a dict with exactly the keys the portfolio page expects:
        ticker, roe, roce, debt_to_equity,
        revenue_cagr_5y, revenue_cagr_3y, eps_cagr_5y, eps_cagr_3y

    ROE/ROCE/CAGR values are in percent; debt_to_equity is a ratio. Any metric
    the engine can't compute for this ticker/sector is None (never 0).
    """
    out: Dict = {"ticker": ticker}
    try:
        from analysis.fundamentals.service import default_service
        from analysis.fundamentals.analytics import (
            roe as _roe, roce as _roce, debt_to_equity as _de,
            revenue_cagr as _rev, eps_cagr as _eps,
        )
        cf = default_service().get_fundamentals(ticker)
        if cf is None:
            return out

        out["roe"]             = _val(_roe(cf))
        out["roce"]            = _val(_roce(cf))
        out["debt_to_equity"]  = _val(_de(cf))
        out["revenue_cagr_5y"] = _val(_rev(cf, years=5))
        out["revenue_cagr_3y"] = _val(_rev(cf, years=3))
        out["eps_cagr_5y"]     = _val(_eps(cf, years=5))
        out["eps_cagr_3y"]     = _val(_eps(cf, years=3))
        return out

    except Exception as _e:
        _log.warning("portfolio_fundamentals.fetch_fundamentals(%s) failed: %s", ticker, _e)
        return out


def batch_fetch_fundamentals(tickers: List[str]) -> List[Dict]:
    """Fundamentals for a list of tickers; per-ticker failures degrade to {'ticker': t}."""
    return [fetch_fundamentals(t) for t in tickers]


def _is_lender(fund: Dict) -> bool:
    """Banks, NBFCs and insurers (CLAUDE.md rule 3, via analysis/sector_classification.py).
    ROCE is not meaningful for them: borrowed money is their raw material, so "capital
    employed" is not comparable with an industrial company's. They are judged on ROE
    (and P/B for valuation). ``fund["is_financial"]`` wins when the caller already knows."""
    if fund.get("is_financial") is not None:
        return bool(fund["is_financial"])
    try:
        from analysis.sector_classification import classify_sector
        from data.universe import get_sector
        t = str(fund.get("ticker") or "")
        return bool(t) and classify_sector(get_sector(t)).is_financial
    except Exception:
        return False


def lender_keys(ticker: str, sector: Optional[str] = None, name: Optional[str] = None) -> Dict:
    """``ticker`` + ``is_financial`` for a quality-score input dict, so a caller
    building its own metrics dict can't let a bank's ROCE into the score."""
    out: Dict = {"ticker": ticker}
    if sector:
        try:
            from analysis.sector_classification import classify_sector
            out["is_financial"] = bool(classify_sector(sector, name=name).is_financial)
        except Exception:
            pass   # _is_lender falls back to the ticker's universe sector
    return out


def compute_quality_score(fund: Dict) -> int:
    """
    0–100 fundamental-quality score from whatever metrics are available.

    Weights: ROE 30, ROCE 30, Revenue CAGR 20, EPS CAGR 20 (banks / NBFCs / insurers: no ROCE,
    see _is_lender). The score is scaled
    by the weight of the metrics actually present, so a stock with only partial
    data isn't unfairly penalised. Returns 0 when nothing is available.

    Inputs are already in percent (ROE/ROCE/CAGR), matching the engine's output.
    """
    score = 0.0
    weight_used = 0.0

    roe_val = fund.get("roe")
    if roe_val is not None:
        score += min(30.0, max(0.0, roe_val * 2.0))   # 15% ROE → full 30 pts
        weight_used += 30.0

    roce_val = None if _is_lender(fund) else fund.get("roce")
    if roce_val is not None:
        score += min(30.0, max(0.0, roce_val * 2.0))  # 15% ROCE → full 30 pts
        weight_used += 30.0

    rev_cagr = fund.get("revenue_cagr_5y")
    if rev_cagr is None:
        rev_cagr = fund.get("revenue_cagr_3y")
    if rev_cagr is not None:
        score += min(20.0, max(0.0, rev_cagr))         # 20% CAGR → full 20 pts
        weight_used += 20.0

    eps_cagr = fund.get("eps_cagr_5y")
    if eps_cagr is None:
        eps_cagr = fund.get("eps_cagr_3y")
    if eps_cagr is not None:
        score += min(20.0, max(0.0, eps_cagr))
        weight_used += 20.0

    if weight_used == 0:
        return 0
    return round(score * 100.0 / weight_used)


def quality_score_coverage(fund: Dict) -> tuple:
    """How many of the 4 metrics compute_quality_score() uses (ROE, ROCE,
    Revenue CAGR, EPS CAGR) are actually available for this ticker, out of 4.

    compute_quality_score() correctly rescales by whichever metrics are
    present, so it's never unfairly penalized for missing data — but a
    score of 85 based on 1 of 4 metrics is a much less reliable read than
    85 based on all 4, and the score alone doesn't disclose that. This is
    an additive helper (kept separate rather than changing
    compute_quality_score()'s return type, since tests/test_portfolio_
    analytics.py asserts plain-int equality on it) so a caller can show
    e.g. "Quality 85 (1/4 metrics)" instead of a bare, equally-confident-
    looking number regardless of how much data backs it.
    """
    available = 0
    lender = _is_lender(fund)
    if fund.get("roe") is not None:
        available += 1
    if not lender and fund.get("roce") is not None:
        available += 1
    rev_cagr = fund.get("revenue_cagr_5y")
    if rev_cagr is None:
        rev_cagr = fund.get("revenue_cagr_3y")
    if rev_cagr is not None:
        available += 1
    eps_cagr = fund.get("eps_cagr_5y")
    if eps_cagr is None:
        eps_cagr = fund.get("eps_cagr_3y")
    if eps_cagr is not None:
        available += 1
    return available, (3 if lender else 4)
