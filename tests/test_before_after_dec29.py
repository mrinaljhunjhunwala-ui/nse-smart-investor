"""Before / after of the two record-keeping fixes that would change past figures (check-up numbers 11 and 12)."""
import datetime as dt

import pandas as pd

from analysis import app_scorecard as sc


def _row(day, ticker, score, stage, ret, source="shadow_auto"):
    return {"logged_date": day, "ticker": ticker, "verdict": "BUY", "source": source, "composite_score": score,
            "lab_stage": stage, "ret_5d": ret, "ew_ret_5d": 1.0}


def _ledger():
    return pd.DataFrame([_row("2026-12-16", "OLD.NS", 66, 2, 2.3),      # before the 75+ rule: a buy then
                         _row("2026-12-18", "GOOD.NS", 80, 2, 4.3),
                         _row("2026-12-18", "LOW.NS", 68, 2, -5.7),     # shown as "watch"
                         _row("2026-12-18", "DOWN.NS", 80, 4, -5.7),    # shown as "watch"
                         _row("2026-12-18", "HAND.NS", 68, 2, 1.3, "analyze_stock")])


def test_watch_picks_are_left_out_only_since_the_buy_bar():
    assert sorted(sc.without_watch_picks(_ledger())["ticker"]) == ["GOOD.NS", "HAND.NS", "OLD.NS"]
    assert sc.without_watch_picks(pd.DataFrame()).empty and sc.without_watch_picks(None) is None


def test_average_stock_counted_from_the_evening_before():
    levels = {"2026-12-01": 100.0, "2026-12-02": 102.0, "2026-12-03": 104.04}
    assert round(sc.avg_change(levels, "2026-12-02", "2026-12-03"), 6) == 2.0
    assert round(sc.avg_change(levels, "2026-12-02", "2026-12-03", evening_before=True), 6) == 4.04
    assert sc.avg_change(levels, "2026-12-01", "2026-12-03", evening_before=True) is None


def test_before_and_after_table():
    trades = pd.DataFrame([{"status": "CLOSED", "price": 100.0, "exit_price": 105.0, "action": "BUY",
                            "timestamp": "2026-12-02T09:15", "exit_time": "2026-12-03T15:00", "exit_reason": ""}])
    levels = {"2026-12-01": 100.0, "2026-12-02": 102.0, "2026-12-03": 104.04}
    rows = sc.before_after(_ledger(), trades, levels, dt.date(2026, 12, 29))
    got = {r["Figure"]: (r["Now"], r["After"]) for r in rows}
    assert got["Main's BUY calls, December, 1 week, against the average stock"] == ("-2.00 (5 calls)", "+1.33 (3 calls)")
    assert got["My Account paper trades, since start, against the average stock"] == ("+2.70 (1 trade)", "+0.66 (1 trade)")
