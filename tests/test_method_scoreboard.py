"""Offline checks for the simple live scoreboard on Verdict Calibration."""
import pandas as pd
import pytest

from analysis import method_scoreboard as MS
from analysis.lab.books import CAPITAL


def _call(day, ticker, ret, ew):
    return {"logged_date": day, "ticker": ticker, "source": "shadow_auto", "verdict": "BUY",
            "ret_5d": ret, "ew_ret_5d": ew}


LEDGER = pd.DataFrame([_call("2026-11-02", "A.NS", 7.1, 8.2), _call("2026-11-03", "A.NS", 5.1, 8.2),
                       _call("2026-11-03", "B.NS", -3.0, 8.2), _call("2026-12-01", "C.NS", 3.3, 1.0),
                       _call("2026-12-28", "D.NS", None, None)])
DAILY = {"2026-11-27": {"books": {"main": CAPITAL}, "avg_stock": 100.0},
         "2026-11-30": {"books": {"main": CAPITAL * 1.02}, "avg_stock": 101.0},
         "2026-12-28": {"books": {"main": CAPITAL * 1.02 * 0.99}, "avg_stock": 101.0 * 0.96}}


def test_sign_colour_and_words_always_agree():
    for gap in (-7.2, -1.4, -0.5, -0.49, 0.0, 0.3, 0.5, 0.51, 2.5, 6.8):
        txt, tone = MS.cell_words({"gap": gap, "days": 9})
        assert (txt[0], tone) in {("+", "ahead"), ("−", "behind"), ("l", "level")}
        assert "₹0" not in txt
    assert MS.cell_words(None) == ("no results", "none")


def test_a_gain_smaller_than_the_average_stock_is_behind():
    c = MS.call_months(LEDGER[LEDGER["ticker"] == "A.NS"])["2026-11"]
    assert c == {"gap": pytest.approx(6.1 - 0.3 - 8.2), "days": 2}
    assert MS.cell_words(c) == ("−₹2", "behind")


def test_book_months_chain_from_the_month_before():
    m = MS.book_months(DAILY, "main")
    assert m["2026-11"]["gap"] == pytest.approx(1.0)
    assert m["2026-12"]["gap"] == pytest.approx(3.0)     # lost 1% while the average stock lost 4%
    assert MS.book_months(DAILY, "steady") == {} == MS.book_months(None, "main")


def test_scoreboard_months_and_ungraded_calls():
    b = MS.scoreboard(MS.call_ledgers(LEDGER, None), DAILY, n_months=1)
    assert b["months"] == ["2026-12"] and [r["name"] for r in b["rows"]] == ["Main score", "Lab score",
                                                                            "Steady climbers"]
    assert MS.scoreboard(MS.call_ledgers(None, None), None)["months"] == []


def test_call_stocks_show_losers_too():
    s = MS.call_stocks(LEDGER, "2026-11")
    assert (s["n"], s["n_up"], s["n_down"]) == (2, 1, 1)
    assert MS.stocks_line(s) == {"count": "2 stocks: 1 up, 1 down", "up": "A.NS +5.8%", "down": "B.NS −3.3%"}


def test_book_stocks_only_the_months_it_was_held():
    r = pd.DataFrame([
        {"ticker": "X", "timestamp": "2026-11-20T09:15", "exit_time": "2026-12-05T15:30", "status": "CLOSED",
         "net_pct": -4.0},
        {"ticker": "Y", "timestamp": "2026-12-15T09:15", "exit_time": None, "status": "OPEN", "net_pct": 6.0}])
    assert MS.book_stocks(r, "2026-11")["n"] == 1
    assert [x["ticker"] for x in MS.book_stocks(r, "2026-12")["up"]] == ["Y"]
    assert MS.book_stocks(r, "2027-01")["n"] == 1 and MS.book_stocks(None, "2026-12")["n"] == 0


def test_a_stock_bought_twice_counts_once_at_its_average():
    r = pd.DataFrame([
        {"ticker": "X", "timestamp": "2026-12-01", "status": "CLOSED", "exit_time": "2026-12-05", "net_pct": -10.0},
        {"ticker": "X", "timestamp": "2026-12-08", "status": "OPEN", "exit_time": None, "net_pct": 4.0}])
    s = MS.book_stocks(r, "2026-12")
    assert s["n"] == 1 and s["down"] == [{"ticker": "X", "pct": -3.0}]


def test_main_and_lab_are_measured_the_same_way_from_labs_first_day():
    main = pd.DataFrame([_call("2026-11-02", "A.NS", 1.3, 0.0), _call("2026-12-01", "B.NS", 20.3, 1.0),
                         _call("2026-12-14", "C.NS", 3.3, 1.0), _call("2026-12-15", "D.NS", None, None)])
    lab = pd.DataFrame([dict(_call("2026-12-14", "X.NS", 3.3, 1.0), source="lab_top_picks"),
                        dict(_call("2026-12-10", "W.NS", 9.9, 1.0), source="lab_tomorrow_watchlist")])
    c = MS.call_ledgers(main, lab)
    assert c["start"] == "2026-12-14"
    m, lb = (MS.call_months(c[k]) for k in ("main", "lab"))
    assert m["2026-12"] == lb["2026-12"] == {"gap": pytest.approx(2.0), "days": 1}   # 1 Dec is left out
    assert m["2026-11"]["gap"] == pytest.approx(1.0)                                 # earlier months stay whole
    kinds = {r["name"]: r["kind"] for r in MS.scoreboard(c, DAILY)["rows"]}
    assert kinds == {"Main score": MS.CALLS, "Lab score": MS.CALLS, "Steady climbers": MS.ACCOUNT}
