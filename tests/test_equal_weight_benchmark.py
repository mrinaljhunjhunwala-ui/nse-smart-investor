"""Equal-weight scan-universe benchmark (analysis.sector_baskets.equal_weight_return)."""
import datetime as dt

import pandas as pd
import pytest

from analysis.sector_baskets import equal_weight_return

D0, D1, D2 = dt.date(2026, 9, 21), dt.date(2026, 9, 22), dt.date(2026, 9, 23)


def _closes(rows):
    return pd.DataFrame(rows, columns=["symbol", "date", "close"])


def test_plain_mean_of_each_names_own_return():
    c = _closes([("A", D0, 100), ("A", D1, 105), ("A", D2, 110),     # +10%
                 ("B", D0, 50), ("B", D1, 49), ("B", D2, 49)])        # -2%
    assert equal_weight_return(c, D0, D2, min_names=2) == pytest.approx(4.0)


def test_drops_names_with_a_gap_or_a_split_sized_move():
    c = _closes([("A", D0, 100), ("A", D1, 101), ("A", D2, 102),
                 ("B", D0, 100), ("B", D2, 300),                     # missing D1
                 ("C", D0, 100), ("C", D1, 50), ("C", D2, 50)])       # 1:2 split
    assert equal_weight_return(c, D0, D2, min_names=1) == pytest.approx(2.0)


def test_none_when_window_not_covered_or_too_few_names():
    c = _closes([("A", D0, 100), ("A", D1, 101)])
    assert equal_weight_return(c, D0, D2, min_names=1) is None
    assert equal_weight_return(c, D0, D1, min_names=2) is None
