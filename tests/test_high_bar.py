"""High bar (owner, 17 Dec 2026; studies HIGH_BAR_2026-12.md): BUY only at score 75+ AND lab trend stage 2."""
import numpy as np
import pandas as pd

from analysis.high_bar import HIGH_BAR_SCORE, high_bar_reason
from analysis.score import _lab_sidecar


def test_bar_is_75():
    assert HIGH_BAR_SCORE == 75


def test_passes_at_75_in_stage_2():
    assert high_bar_reason(75.0, 2) is None
    assert high_bar_reason(88.4, 2) is None


def test_score_under_bar():
    r = high_bar_reason(74.9, 2)
    assert r and "75" in r


def test_not_in_uptrend():
    r = high_bar_reason(80, 3)
    assert r and "uptrend" in r


def test_unknown_stage_or_score_fails():
    assert high_bar_reason(80, None)
    assert high_bar_reason(None, 2)
    assert high_bar_reason(float("nan"), 2)


def _bars(trend, n=300):
    c = 100 * np.exp(np.cumsum(np.full(n, trend)))
    idx = pd.bdate_range("2025-01-01", periods=n)
    return pd.DataFrame({"Open": c, "High": c * 1.01, "Low": c * 0.99, "Close": c, "Volume": 1e5}, index=idx)


def test_lab_sidecar_uptrend_and_downtrend():
    st, hi = _lab_sidecar(_bars(0.002))
    assert st == 2 and 0 <= hi <= 20
    assert _lab_sidecar(_bars(-0.002))[0] == 4


def test_lab_sidecar_short_history_is_none():
    assert _lab_sidecar(_bars(0.002, n=30)) == (None, None)


def test_crash_guard_boundaries():
    """Crash guard (owner, 23 Dec 2026): a -9.5% day in the last 3 sessions blocks a BUY; unknown never blocks."""
    assert high_bar_reason(80, 2, -9.4) is None
    assert high_bar_reason(80, 2, None) is None
    assert high_bar_reason(80, 2, float("nan")) is None
    r = high_bar_reason(80, 2, -20.0)
    assert r and "Fell 20%" in r and "crash" in r
    assert high_bar_reason(80, 2, -10.0)
    assert high_bar_reason(80, 2, -9.5)
    assert high_bar_reason(80, 2, -9.99)   # a 10% lower-circuit day after price-step rounding (SBCL)
    assert "75" in high_bar_reason(70, 2, -20.0)   # score reason still comes first


def test_worst_drop_3d():
    from analysis.score import _worst_drop_3d
    df = pd.DataFrame({"Close": [100, 80, 84, 86.52, 90]})   # -20% is 4 sessions back: out of the window
    assert _worst_drop_3d(df) == 3.0
    df = pd.DataFrame({"Close": [100, 100, 80, 84, 86.52]})
    assert _worst_drop_3d(df) == -20.0
    assert _worst_drop_3d(pd.DataFrame({"Close": [1.0, 2.0, 3.0]})) is None
