"""The two record-keeping fixes that changed past figures (check-up numbers 11 and 12, owner's OK 29 Dec 2026)."""
import datetime as dt

import pandas as pd
import pytest

from analysis import app_scorecard as sc
from analysis import method_scoreboard as ms
from analysis import verdict_ledger as vl
from dashboard.shared.pick_freshness import compose_finalverdict_for_card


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
    assert sc.without_watch_picks(pd.DataFrame()).empty and sc._buys(None).empty


def test_watch_picks_no_longer_count_as_buy_calls():
    high, before = sc.main_buy_rows(_ledger())
    assert (high["w1"]["n"], before["w1"]["n"]) == (1, 1)
    cell = ms.call_months(_ledger())["2026-12"]                        # GOOD, HAND and OLD, not LOW or DOWN
    assert cell["gap"] == pytest.approx((3.0 + 0.0 + 1.0) / 3)
    lab = _ledger().assign(source="lab_top_picks")                     # the Lab's own calls are untouched
    assert len(sc._buys(lab)) == 5


def test_average_stock_counted_from_the_evening_before():
    levels = {"2026-12-01": 100.0, "2026-12-02": 102.0, "2026-12-03": 104.04}
    assert round(sc.avg_change(levels, "2026-12-02", "2026-12-03"), 6) == 2.0
    assert round(sc.avg_change(levels, "2026-12-02", "2026-12-03", evening_before=True), 6) == 4.04
    trades = pd.DataFrame([{"status": "CLOSED", "price": 100.0, "exit_price": 105.0, "action": "BUY",
                            "timestamp": "2026-12-02T09:15", "exit_time": "2026-12-03T15:00", "exit_reason": ""}])
    (row,) = sc.paper_rows(trades, levels, dt.date(2026, 12, 29))
    assert row["all"]["avg_stock_pct"] == pytest.approx(4.04)


def test_a_watch_pick_is_logged_apart_and_never_as_a_buy(monkeypatch):
    calls = []
    monkeypatch.setattr(vl, "log_verdict", lambda **k: calls.append(k) or 1)
    watch = {"ticker": "LOW", "score": 71, "action": "STRONG BUY", "tier": "watch", "not_buy_reason": "Score 71"}
    shown = compose_finalverdict_for_card(watch)
    compose_finalverdict_for_card({**watch, "ticker": "GOOD", "score": 82, "tier": "strong"})
    assert [(c["ticker"], c["source"]) for c in calls] == [("LOW.NS", "shadow_watch"), ("GOOD.NS", "shadow_auto")]
    assert calls[0]["final_verdict"].verdict == "WATCH"
    assert calls[1]["final_verdict"].verdict in ("BUY", "STRONG BUY") and shown.verdict in ("BUY", "STRONG BUY")


def test_a_watch_card_never_hides_a_buy_logged_later_that_day():
    rows = pd.DataFrame([
        {"logged_date": "2026-12-30", "logged_at": "2026-12-30T09:30", "ticker": "A.NS", "source": "shadow_watch"},
        {"logged_date": "2026-12-30", "logged_at": "2026-12-30T12:00", "ticker": "A.NS", "source": "shadow_auto"},
        {"logged_date": "2026-12-30", "logged_at": "2026-12-30T15:50", "ticker": "A.NS", "source": "analyze_page"},
        {"logged_date": "2026-12-30", "logged_at": "2026-12-30T09:30", "ticker": "B.NS", "source": "shadow_watch"}])
    assert dict(vl.dedupe_picks(rows)[["ticker", "source"]].values) == {"A.NS": "shadow_auto", "B.NS": "shadow_watch"}
