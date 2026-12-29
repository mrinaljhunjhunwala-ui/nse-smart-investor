"""Offline maths checks for analysis/app_scorecard.py."""
import datetime as dt

import pandas as pd
import pytest

from analysis import app_scorecard as AS


def test_verdict_bands():
    assert AS.verdict(29, 5.0).startswith("Too early")
    assert AS.verdict(30, 0.6) == "Beating"
    assert AS.verdict(30, -0.6) == "Lagging"
    assert AS.verdict(30, 0.4) == "About level"


def test_stats_drops_missing_and_averages():
    s = AS.stats([(1.0, 0.5), (-1.0, 0.5), (None, 1.0), (2.0, None)])
    assert s["n"] == 2 and s["win_pct"] == 50.0
    assert s["avg_pct"] == 0.0 and s["avg_stock_pct"] == 0.5 and s["diff"] == -0.5


def _ledger(n, day, ret5, ew5, tag="T", **kw):
    return pd.DataFrame([{"logged_date": day, "ticker": f"{tag}{i}", "source": "shadow_auto", "verdict": "BUY",
                          "ret_5d": ret5, "ew_ret_5d": ew5, "ret_20d": None, "ew_ret_20d": None, **kw}
                         for i in range(n)])


def test_main_buys_split_high_bar_and_charges():
    led = pd.concat([_ledger(30, "2026-12-18", 2.0, 1.0, composite_score=80, lab_stage=2),
                     _ledger(5, "2026-12-18", 9.0, 1.0, tag="U", composite_score=70, lab_stage=2),   # under the bar
                     _ledger(3, "2026-12-01", -1.0, 0.0, composite_score=60, lab_stage=1)])
    high, early = AS.main_buy_rows(led)
    assert high["w1"]["n"] == 30
    assert high["w1"]["avg_pct"] == pytest.approx(2.0 - AS.ROUND_TRIP_PCT)
    assert high["w1"]["verdict"] == "Beating"
    assert high["all"]["n"] == 30            # longest graded horizon = 5d here
    assert early["w1"]["n"] == 3 and early["w1"]["verdict"].startswith("Too early")


def test_watchlist_rows_by_bucket():
    led = _ledger(2, "2026-12-10", 1.0, 0.0).assign(source="tomorrow_watchlist", bucket=["breakout", "reversal_bull"])
    br, rv = AS.watchlist_rows(led)
    assert br["w1"]["n"] == 1 and rv["w1"]["n"] == 1


def test_paper_trades_booked_and_real_fill_note():
    levels = {"2026-11-30": 100.0, "2026-12-01": 101.0, "2026-12-10": 102.0}   # counted from 30 Nov
    trades = pd.DataFrame([
        {"status": "CLOSED", "action": "BUY", "price": 100.0, "exit_price": 92.0, "timestamp": "2026-12-01 10:00",
         "exit_time": "2026-12-10 15:00", "exit_reason": "Stop; actual fill was ₹90.00"},
        {"status": "OPEN", "action": "BUY", "price": 50.0, "exit_price": None, "timestamp": "2026-12-02",
         "exit_time": None, "exit_reason": None}])
    (row,) = AS.paper_rows(trades, levels, dt.date(2026, 12, 21))
    assert row["all"]["n"] == 1 and row["w1"]["n"] == 0 and row["m1"]["n"] == 1
    assert row["all"]["avg_pct"] == pytest.approx(-8.0 - AS.ROUND_TRIP_PCT)
    assert row["all"]["avg_stock_pct"] == pytest.approx(2.0)
    assert "-10.30%" in row["note"]


def test_guard_flags_direction():
    log = [{"ret_5": -3.0, "avg_5": 1.0, "ret_20": None, "avg_20": None}] * 30
    (row,) = AS.kv_ledger_rows(log, "Guard", "ret_{h}", "avg_{h}", (5, 10, 20), direction=-1)
    assert row["w1"]["win_pct"] == 100.0 and row["w1"]["diff"] == pytest.approx(4.0)
    assert row["w1"]["verdict"] == "Beating" and row["all"]["n"] == 30 and row["m1"]["n"] == 0


def test_curve_windows_vs_average_stock():
    days = [f"2026-11-{d:02d}" for d in range(1, 31)]
    series = {d: 100.0 + i for i, d in enumerate(days)}
    levels = {d: 100.0 for d in days}
    w = AS.curve_windows(series, levels)
    assert w["all"]["n"] == 29 and w["all"]["avg_pct"] == pytest.approx(29.0)
    assert w["w1"]["n"] == 5 and w["all"]["avg_stock_pct"] == 0.0


def test_lab_rows_from_daily():
    daily = {"2026-12-01": {"avg_stock": 100, "books": {"main": 1_000_000}},
             "2026-12-02": {"avg_stock": 101, "books": {"main": 1_020_000}}}
    (row,) = AS.lab_rows(daily, {"main": "Main account"})
    assert row["source"] == "Lab app · Main account"
    assert row["all"]["avg_pct"] == pytest.approx(2.0) and row["all"]["avg_stock_pct"] == pytest.approx(1.0)


def test_portfolio_holdings_snapshot_and_rows():
    hold = AS.portfolio_holdings({"Papa": [{"ticker": "ABC.NS", "quantity": 10, "avg_buy_price": 100}]},
                                 [{"ticker": "X", "quantity": 1, "avg_buy_price": 1}])
    assert list(hold) == ["Papa"]
    assert AS.portfolio_holdings(None, [{"ticker": "X"}]) == {"My Portfolio (all holdings)": [{"ticker": "X"}]}
    snap = AS.portfolio_snapshot(hold, {"ABC": 110.0})
    assert snap == {"Papa": {"value": 1100.0, "invested": 1000.0}}
    assert AS.portfolio_snapshot(hold, {}) == {"Papa": {"value": 1000.0, "invested": 1000.0}}
    hist = {"2026-12-21": snap, "2026-12-22": {"Papa": {"value": 1210.0, "invested": 1000.0}}}
    (row,) = AS.portfolio_rows(hist, {"2026-12-21": 100.0, "2026-12-22": 100.0})
    assert row["all"]["avg_pct"] == pytest.approx(10.0) and row["all"]["verdict"].startswith("Too early")


def test_table_cells_plain():
    rows = AS.main_buy_rows(pd.DataFrame())
    t = AS.table(rows)
    assert list(t.columns) == ["Source", "1 week", "1 month", "Since start", "Note"]
    assert (t["1 week"] == "No graded results yet").all()


def test_ew_levels_chains_ledger_then_lab():
    led = pd.DataFrame({"logged_date": ["2026-12-14", "2026-12-15"], "ew_ret_1d": [1.0, -1.0]})
    lv = AS.ew_levels(led, {"2026-12-16": 50.0, "2026-12-17": 55.0})
    assert lv["2026-12-14"] == 100.0 and lv["2026-12-15"] == pytest.approx(101.0)
    assert lv["2026-12-16"] == pytest.approx(99.99)
    assert lv["2026-12-17"] == pytest.approx(99.99 * 1.1)
    assert AS.avg_change(lv, "2026-12-14", "2026-12-17") == pytest.approx(9.989)
