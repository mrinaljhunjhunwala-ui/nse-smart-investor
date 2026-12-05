"""Stale or too-short price history must give an unknown 1-day change, never 0."""
from types import SimpleNamespace

import pandas as pd

from analysis.movers import sector_moves
from analysis.score import score_dataframe
from analysis.verdict_ledger import session_date
from dashboard.shared.cache import _fresh_return_1d


def _row(r, d):
    return SimpleNamespace(return_1d=r, last_bar_date=d)


def test_stale_dated_row_excluded_from_sector_median():
    today = session_date().isoformat()
    scored = {
        "A": {"sector": "IT", "return_1d": _fresh_return_1d(_row(1.0, today))},
        "B": {"sector": "IT", "return_1d": _fresh_return_1d(_row(2.0, today))},
        "C": {"sector": "IT", "return_1d": _fresh_return_1d(_row(3.0, today))},
        "D": {"sector": "IT", "return_1d": _fresh_return_1d(_row(-50.0, "2020-01-01"))},
        "E": {"sector": "IT", "return_1d": _fresh_return_1d(_row(4.0, None))},  # old snapshot: keep
    }
    assert scored["D"]["return_1d"] is None
    (it,) = sector_moves(scored)
    assert it["names"] == 4 and it["median_pct"] == 2.5


def test_one_bar_stock_change_is_none_not_zero():
    idx = pd.bdate_range("2026-01-01", periods=1)
    df = pd.DataFrame({"Open": [100.0], "High": [101.0], "Low": [99.0], "Close": [100.0],
                       "Volume": [1e5]}, index=idx)
    cs = score_dataframe(df, "X.NS")
    assert cs.return_1d is None and cs.last_bar_date == "2026-01-01"
    assert sector_moves({k: {"sector": "IT", "return_1d": cs.return_1d} for k in "ABC"}) == []
