"""Markets page audit fixes: unknown change shows a dash, breadth equal-close is not a decline,
the FII/DII 5-day read is withheld when stale or mixed."""
import datetime as dt

import pandas as pd

from analysis import fii_dii
from dashboard.shared.ui_components import ticker_table


def _row(chg_pct):
    return {"sym": "ABC", "price": 100.0, "chg": 0.0, "chg_pct": chg_pct}


def test_ticker_table_unknown_change_is_dash_not_zero():
    html = ticker_table([_row(None), _row(float("nan"))])
    assert "0.00%" not in html and "nan" not in html
    assert html.count("–") >= 4
    assert "+1.50%" in ticker_table([_row(1.5)])


def _flows(dates, source="nse"):
    return pd.DataFrame({"date": dates, "fii_net": 1.0, "dii_net": 1.0, "source": source})


# Fri 4 Dec 2026 is the last closed session in these tests.
_TODAY = dt.date(2026, 12, 4)
_FRESH = ["2026-11-27", "2026-11-30", "2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04"]


def test_regime_window_fresh_has_no_warning():
    rows, span, warn = fii_dii.regime_window(_flows(_FRESH), today=_TODAY)
    assert warn is None and len(rows) == 5 and "04 Dec" in span


def test_regime_window_stale_is_withheld():
    old = ["2026-10-01", "2026-10-02", "2026-10-05", "2026-10-06", "2026-10-07"]
    rows, span, warn = fii_dii.regime_window(_flows(old), today=_TODAY)
    assert rows.empty and warn


def test_regime_window_mixed_sources_withheld():
    df = _flows(_FRESH)
    df.loc[df.index[-1], "source"] = "nse_exchange_only"
    _, _, warn = fii_dii.regime_window(df, today=_TODAY)
    assert warn and "mix" in warn


def test_breadth_equal_close_is_unchanged_not_decline(monkeypatch):
    import data.fetcher as fetcher
    from dashboard.shared.chart_helpers import compute_market_breadth

    idx = pd.bdate_range(end="2026-12-04", periods=30)

    def _df(last, prev):
        close = [100.0] * 28 + [prev, last]
        return pd.DataFrame({"Close": close, "High": close, "Low": close}, index=idx)

    bars = {"UP.NS": _df(101, 100), "FLAT.NS": _df(100, 100), "DOWN.NS": _df(99, 100)}
    stale = _df(99, 100)
    stale.index = stale.index - pd.Timedelta(days=7)  # last bar a week older than the rest
    bars["STALE.NS"] = stale
    monkeypatch.setattr(fetcher, "fetch_single", lambda t, period="1y": bars[t])
    out = compute_market_breadth(tuple(bars))
    assert (out["advance"], out["decline"], out["unchanged"], out["total"]) == (1, 1, 1, 3)
