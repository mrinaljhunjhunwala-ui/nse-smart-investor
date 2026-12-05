"""Analyze Stock audit fixes: lender ROCE kept out of quality, horizon date on a
trading day, no reference-levels card on a non-buy call."""
import datetime as dt
from pathlib import Path

from analysis.portfolio_fundamentals import compute_quality_score, lender_keys
from utils.nse_holidays import prev_trading_day, roll_to_trading_day

_PAGE = Path(__file__).resolve().parents[1] / "dashboard" / "pages" / "05_analyze_stock.py"


def test_lender_roce_ignored_in_page_quality_input():
    # Same dict the page builds: metrics + lender_keys(ticker, cs.sector, name).
    metrics = {"roe": 15.0, "roce": 2.0}
    bank = dict(metrics, **lender_keys("HDFCBANK.NS", "Banking", "HDFC Bank"))
    assert bank["is_financial"] is True
    assert compute_quality_score(bank) == compute_quality_score({"roe": 15.0, "is_financial": True})
    assert compute_quality_score(bank) > compute_quality_score(dict(metrics, is_financial=False))
    src = _PAGE.read_text(encoding="utf-8")
    assert "lender_keys" in src and "_fv_metrics.update(" in src


def test_horizon_date_rolls_to_trading_day():
    assert roll_to_trading_day(dt.date(2026, 12, 5)) == dt.date(2026, 12, 7)   # Sat -> Mon
    assert roll_to_trading_day(dt.date(2026, 12, 7)) == dt.date(2026, 12, 7)
    assert prev_trading_day(dt.date(2026, 12, 7)) == dt.date(2026, 12, 4)      # Mon -> Fri


def test_no_levels_card_on_sell():
    src = _PAGE.read_text(encoding="utf-8")
    gate = src.index('if cs.action not in ("STRONG BUY", "BUY"):')
    card = src.index('"Reference levels",')
    assert gate < card and "No buy plan" in src[gate:card]
