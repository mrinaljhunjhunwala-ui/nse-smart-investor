"""A bonus issue between the buy and the check is not a loss (SBCL, 24 Dec 2026)."""
import pandas as pd
import pytest

from analysis import verdict_ledger as vl


def _rows(price_5d, ret_5d, logged="2026-12-21", ticker="SBCL.NS"):
    row = {"ticker": ticker, "logged_date": logged, "entry_price": 1261.6}
    for h in vl.HORIZONS_DAYS:
        row[f"price_{h}d"], row[f"ret_{h}d"] = None, None
    row["price_5d"], row["ret_5d"] = price_5d, ret_5d
    return pd.DataFrame([row])


def test_a_return_measured_from_old_shares_is_corrected():
    got = vl._fix_known_splits(_rows(410.0, -63.8448))
    assert got.at[0, "ret_5d"] == pytest.approx(8.47, abs=0.01)


@pytest.mark.parametrize("frame", [
    _rows(410.0, 8.47),                                  # buying close already in new shares
    _rows(1134.0, -10.0, logged="2026-12-10"),           # checked before the bonus
    _rows(410.0, -63.8448, ticker="OTHER.NS"),           # a real fall in another stock
])
def test_other_returns_are_left_alone(frame):
    before = frame["ret_5d"].iloc[0]
    assert vl._fix_known_splits(frame)["ret_5d"].iloc[0] == before
