"""analysis.tw_scorecard — Nifty-relative and market-split stats for settled picks."""
import pandas as pd

from analysis.tw_scorecard import (
    follow_through_rate, prior_picks, row_direction, settle_stats, split_by_market, verdict,
)


def test_down_call_in_falling_market_hits_but_barely_beats_nifty():
    # Stock -3%, Nifty -2.5%: a Hit on the ±2% rule, only +0.5% vs the index.
    s = settle_stats([(-1, -3.0, -2.5)])
    assert s["hit"] == 1 and s["hit_rate"] == 100.0
    assert s["beat_rate"] == 100.0
    assert abs(s["mean_vs_nifty"] - 0.5) < 1e-9


def test_up_call_that_rose_less_than_nifty_does_not_beat_it():
    s = settle_stats([(1, 2.5, 4.0)])
    assert s["hit"] == 1
    assert s["beat_rate"] == 0.0
    assert abs(s["mean_vs_nifty"] + 1.5) < 1e-9


def test_band_and_worst():
    s = settle_stats([(1, 2.0, 0.0), (1, -2.0, 0.0), (1, 1.0, 0.0), (-1, 7.0, 0.0)])
    assert (s["hit"], s["miss"], s["flat"], s["n"]) == (1, 2, 1, 4)
    assert s["worst"] == -7.0          # a down-call that rose 7%


def test_missing_nifty_kept_for_hit_rate_but_not_vs_nifty():
    s = settle_stats([(1, 3.0, None), (1, 3.0, 1.0)])
    assert s["n"] == 2 and s["n_vs"] == 1
    assert s["mean_vs_nifty"] == 2.0


def test_bad_rows_skipped_and_empty_is_safe():
    s = settle_stats([(1, None, 0.0), (0, 5.0, 0.0), (1, float("nan"), 0.0)])
    assert s["n"] == 0 and s["hit_rate"] is None and s["beat_rate"] is None and s["worst"] is None


def test_split_by_market_groups_and_orders():
    rows = [(-1, -4.0, -2.0), (1, -3.0, -2.0), (-1, 1.0, 1.5), (1, 2.0, 1.5), (1, 2.0, None)]
    out = split_by_market(rows)
    assert [(m, side) for m, side, _ in out] == [
        ("Nifty down", "bearish"), ("Nifty down", "bullish"),
        ("Nifty up", "bearish"), ("Nifty up", "bullish"),
    ]
    assert sum(s["n"] for _, _, s in out) == 4   # the row without Nifty is dropped


def test_follow_through_rules_shared_by_main_and_lab():
    # Lab buckets: dip / close are up-calls, breakdown a down-call; no bucket falls back to the posture.
    assert [row_direction({"bucket": b}) for b in ("dip", "close", "breakout", "breakdown")] == [1, 1, 1, -1]
    assert row_direction({"composite_action": "AVOID", "composite_score": 70}) == -1
    assert row_direction({"composite_action": "BUY", "composite_score": 30}) == -1
    assert [verdict(1, 2.0), verdict(-1, 2.0), verdict(1, 1.9), verdict(1, None)] == ["Hit", "Miss", "Flat", "Pending"]


def test_prior_picks_and_follow_through_rate():
    led = pd.DataFrame([
        {"logged_date": "2026-12-14", "ticker": "T.NS", "composite_score": 90, "ret_5d": None, "nifty_ret_5d": None},
        {"logged_date": "2026-12-11", "ticker": "A.NS", "composite_score": 60, "ret_5d": 3.0, "nifty_ret_5d": 1.0},
        {"logged_date": "2026-12-11", "ticker": "B.NS", "composite_score": 80, "ret_5d": -3.0, "nifty_ret_5d": 1.0},
        {"logged_date": "2026-12-11", "ticker": "B.NS", "composite_score": 80, "ret_5d": -3.0, "nifty_ret_5d": 1.0},
        {"logged_date": "2026-12-10", "ticker": "C.NS", "composite_score": 70, "ret_5d": 0.5, "nifty_ret_5d": 0.0},
    ])
    p = prior_picks(led, "2026-12-14")      # today's session left out, duplicate dropped, newest then score
    assert list(p["ticker"]) == ["B.NS", "A.NS", "C.NS"]
    assert prior_picks(None, "2026-12-14") is None
    ft, n, _ = follow_through_rate(led)
    assert (ft, n) == (None, 3)              # under 5 settled: no rate yet
    more = pd.concat([led, led.assign(logged_date="2026-12-09")])
    ft, n, stats = follow_through_rate(more)
    assert n == 6 and ft == stats["hit_rate"] and abs(ft - 100 * 2 / 6) < 1e-9   # A hit, B miss, C flat, twice


def test_buy_vs_avg_counts_buy_names_only_after_charges():
    import pandas as pd
    from analysis.tw_scorecard import buy_cell, buy_vs_avg
    df = pd.DataFrame([
        {"logged_date": "2026-12-01", "ticker": "A.NS", "bucket": "breakout", "ret_5d": 3.0, "ew_ret_5d": 1.0},
        {"logged_date": "2026-12-01", "ticker": "B.NS", "bucket": "breakout", "ret_5d": 1.0, "ew_ret_5d": 1.0},
        {"logged_date": "2026-12-02", "ticker": "C.NS", "bucket": "dip", "ret_5d": 0.0, "ew_ret_5d": None},
        {"logged_date": "2026-12-02", "ticker": "D.NS", "bucket": "breakdown", "ret_5d": -9.0, "ew_ret_5d": 0.0},
    ])
    b = buy_vs_avg(df)                               # C has no average-stock number, D is an AVOID call
    assert b["n"] == 2 and b["sessions"] == 1 and abs(b["net_vs_avg"] - 0.7) < 1e-9 and b["beat_pct"] == 50.0
    b = buy_vs_avg(df, ew={"2026-12-02": -1.0})      # the Lab's rows take the main app's average stock
    assert b["n"] == 3 and b["sessions"] == 2 and abs(b["net_vs_avg"] - (0.7 + 0.7) / 2) < 1e-9
    label, value, sub = buy_cell(b, 45.0)
    assert value == "+0.70 pts" and "old hit rate 45%" in sub and "0.3% charges" in sub
    assert buy_cell(buy_vs_avg(pd.DataFrame()))[1] == "–"
