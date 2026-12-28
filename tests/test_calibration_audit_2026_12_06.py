"""Verdict Calibration audit 2026-12-06: dedupe, paused source, pooled bullish
row, too-early / equal-weight-coverage blanking, one date per block, and the
equal-weight benchmark's split filter. In-memory frames only."""
import datetime as dt

import numpy as np
import pandas as pd
import pytest

from analysis import verdict_ledger as vl
from analysis.sector_baskets import equal_weight_return


def _row(i, day, ticker, verdict="BUY", source="shadow_auto", ret=2.0, nif=1.0, ew=0.5,
         at=None, h=20):
    return {"id": i, "logged_at": at or f"{day}T10:{i % 60:02d}:00", "logged_date": day,
            "ticker": ticker, "verdict": verdict, "source": source, "conviction": 70,
            f"ret_{h}d": ret, f"nifty_ret_{h}d": nif, f"ew_ret_{h}d": ew}


def _days(n, start="2026-01-01"):
    return [d.date().isoformat() for d in pd.bdate_range(start, periods=n)]


def test_dedupe_keeps_earliest_logged_at():
    df = pd.DataFrame([_row(1, "2026-11-02", "A.NS", ret=5.0, at="2026-11-02T15:00:00"),
                       _row(2, "2026-11-02", "A.NS", ret=-5.0, at="2026-11-02T09:00:00",
                            source="analyze_page")])
    out = vl.dedupe_picks(df)
    assert list(out["id"]) == [2]


def test_decision_rule_counts_each_pick_once_and_skips_momentum_leaders():
    rows = []
    for k, d in enumerate(_days(40)):
        rows.append(_row(4 * k, d, "A.NS"))
        rows.append(_row(4 * k + 1, d, "A.NS", source="analyze_page", at=f"{d}T15:59:00"))  # dup
        rows.append(_row(4 * k + 2, d, "B.NS"))
        rows.append(_row(4 * k + 3, d, "M.NS", source="momentum_leaders", ret=-9.0))
    res = vl.evaluate_decision_rule(ledger=pd.DataFrame(rows))
    assert res["n"] == 80               # A and B once per day; no momentum_leaders rows
    assert res["mean_alpha"] == pytest.approx(1.5)      # 2.0 vs the average stock's 0.5


def test_calibration_by_and_regime_dedupe():
    df = pd.DataFrame([_row(1, "2026-11-02", "A.NS", at="2026-11-02T09:00:00"),
                       _row(2, "2026-11-02", "A.NS", at="2026-11-02T12:00:00", source="analyze_page")])
    out = vl.calibration_by(group_col="verdict", horizon_days=20, ledger=df)
    assert int(out["n"].sum()) == 1
    reg = vl.regime_calibration(horizon_days=20, nifty_df=None, ledger=df)
    assert int(reg["n"].sum()) == 1


def test_pooled_bullish_row_is_not_the_max_of_rows():
    # BUY beats NIFTY by 1, STRONG BUY lags by 3: pooled mean alpha is -1, not +1.
    df = pd.DataFrame([_row(1, "2026-11-02", "A.NS", "BUY", ret=2.0, nif=1.0),
                       _row(2, "2026-11-02", "B.NS", "STRONG BUY", ret=-2.0, nif=1.0)])
    per = vl.calibration_by(group_col="verdict", horizon_days=20, ledger=df)
    pooled = vl.calibration_by(group_col="_pool", horizon_days=20,
                               ledger=vl.dedupe_picks(df).assign(_pool="bullish")).iloc[0]
    assert per["mean_alpha"].max() == pytest.approx(1.0)
    assert pooled["mean_alpha"] == pytest.approx(-1.0) and pooled["n"] == 2


def test_live_scorecard_ew_needs_80pct_coverage_and_reports_n_ew():
    rows = [_row(i, d, f"T{i}.NS", h=5, ew=(0.5 if i < 7 else np.nan))
            for i, d in enumerate(_days(10))]
    out = vl.live_scorecard(horizon_days=5, source=None, ledger=pd.DataFrame(rows))
    bull = out["summary"].set_index("side").loc["bullish"]
    assert bull["n_ew"] == 7 and np.isnan(bull["mean_edge_ew_pct"])     # 70% < 80%
    rows = [_row(i, d, f"T{i}.NS", h=5, ew=(0.5 if i < 8 else np.nan))
            for i, d in enumerate(_days(10))]
    bull = vl.live_scorecard(horizon_days=5, source=None,
                             ledger=pd.DataFrame(rows))["summary"].set_index("side").loc["bullish"]
    assert bull["mean_edge_ew_pct"] == pytest.approx(1.5)


def test_live_scorecard_pending_excludes_retired_rows():
    rows = [_row(1, "2026-11-02", "A.NS", h=5, ret=np.nan),
            {**_row(2, "2026-11-02", "D.NS", h=5, ret=np.nan), "backfill_misses": vl._MAX_BACKFILL_MISSES}]
    rows[0]["backfill_misses"] = 0
    assert vl.live_scorecard(horizon_days=5, source=None, ledger=pd.DataFrame(rows))["pending"] == 1


def test_results_by_list_blanks_averages_while_too_early():
    rows = pd.DataFrame([_row(i, d, f"T{i}.NS", h=5) for i, d in enumerate(_days(3))])
    out = vl.results_by_list(rows, horizons=(5,)).set_index("list_key").loc["shadow_auto"]
    assert out["status_5"] == "too early"
    assert np.isnan(out["avg_vs_nifty_5"]) and np.isnan(out["avg_vs_nifty_net_5"])
    assert np.isnan(out["avg_vs_all_5"])


def test_results_by_list_vs_all_needs_coverage():
    n = vl.LIST_MIN_DAYS + 5
    rows = pd.DataFrame([_row(i, d, f"T{i}.NS", h=5, ew=(0.5 if i % 2 else np.nan))
                         for i, d in enumerate(_days(n))])
    out = vl.results_by_list(rows, horizons=(5,)).set_index("list_key").loc["shadow_auto"]
    assert out["status_5"] == "scored"
    assert out["avg_vs_nifty_5"] == pytest.approx(1.0)
    assert np.isnan(out["avg_vs_all_5"])


def test_block_stats_keeps_one_logging_date_per_block():
    # Two dates in one 20-session block: only the first date's value counts.
    df = pd.DataFrame({"logged_date": ["2026-01-01", "2026-01-02"], "v": [1.0, -5.0]})
    s = vl._block_stats(df, "v", 20)
    assert s["n_blocks"] == 1 and s["block_mean"] == pytest.approx(1.0)


D0, D1, D2 = dt.date(2026, 9, 21), dt.date(2026, 9, 22), dt.date(2026, 9, 23)


def _closes(rows):
    return pd.DataFrame(rows, columns=["symbol", "date", "close"])


def test_ew_keeps_genuine_big_rise_and_uses_split_days_when_given():
    c = _closes([("A", D0, 100), ("A", D1, 130), ("A", D2, 130),      # +30% genuine move: kept
                 ("B", D0, 100), ("B", D1, 100), ("B", D2, 100),
                 ("C", D0, 100), ("C", D1, 50), ("C", D2, 50)])        # -50%
    assert equal_weight_return(c, D0, D2, min_names=1) == pytest.approx(15.0)   # C dropped as a split
    # With corporate-action dates: C's fall isn't on an ex-date, so it is a real fall.
    assert equal_weight_return(c, D0, D2, min_names=1, split_days={}) == pytest.approx(-20 / 3)
    assert equal_weight_return(c, D0, D2, min_names=1,
                               split_days={"C": [D1]}) == pytest.approx(15.0)
