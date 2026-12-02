"""G2: liquid-name filter that widens the scan universe beyond niftytotalmarket."""
import pandas as pd

from data import universe
from data.nse_delivery import liquid_symbols_from_rows


def _rows(sym, tv_crore, n_days, total_days=20):
    dates = [f"2026-11-{d:02d}" for d in range(1, total_days + 1)]
    return [{"symbol": sym, "date": dt, "close": 100.0, "traded_qty": tv_crore * 1e7 / 100.0}
            for dt in dates[:n_days]]


def test_liquid_filter_keeps_liquid_drops_thin_and_funds():
    df = pd.DataFrame(_rows("ACMECO", 8, 20) + _rows("THINCO", 2, 20)
                      + _rows("SPORADIC", 50, 8)          # trades 8 of 20 days: median 0
                      + _rows("NIFTYBEES", 500, 20) + _rows("HDFCSILVER", 50, 20))
    assert liquid_symbols_from_rows(df) == ["ACMECO"]
    assert liquid_symbols_from_rows(df, min_crore=1) == ["ACMECO", "THINCO"]
    assert liquid_symbols_from_rows(pd.DataFrame()) == []


def test_universe_falls_back_when_store_unreadable(monkeypatch):
    import data.nse_delivery as nd

    def _boom():
        raise RuntimeError("offline")
    monkeypatch.setattr(nd, "ensure_schema", _boom)
    monkeypatch.setattr(universe, "_BHAV_LIQUID", {})
    assert universe._bhavcopy_liquid() == []
    assert len(universe.get_universe("niftytotalmarket")) > 700
