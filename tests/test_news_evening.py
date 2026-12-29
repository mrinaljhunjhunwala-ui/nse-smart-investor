"""Evening news and results reader (owner, 2026-12-13): rating rules, CLI reply, tracking, badge."""
import time
import datetime as dt

import pandas as pd
import pytest

from alerts import news_evening as NE
from analysis import news_rating as NR
from data import news_log

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))


def test_rule_rating_uses_results_surprise_then_classifier():
    good = {"surprise": {"score": 60, "label": "Q3", "profit_yoy_pct": 45.0, "revenue_yoy_pct": 30.0}}
    assert NR.rule_rating(good) == ("good", "Q3 profit +45% YoY, revenue +30%")
    assert NR.rule_rating({"surprise": {"score": -50, "label": "Q3", "profit_yoy_pct": -40.0}})[0] == "bad"
    assert NR.rule_rating({"category": "Resignation of auditor", "headline": "statutory auditor resigned"})[0] == "bad"
    assert NR.rule_rating({"category": "General update", "headline": "Company update"}) == ("routine",
                                                                                         "Company update")


def test_parse_judgement_reads_numbered_lines_and_skips_noise():
    reply = "Here you go:\n1 | good | profit +45% YoY, sales +30%\n**2 | bad | auditor quit**\n9 | good | x\nnope"
    assert NR.parse_judgement(reply, 2) == {1: ("good", "profit +45% YoY, sales +30%"), 2: ("bad", "auditor quit")}


def test_forward_moves_gap_and_horizons():
    idx = pd.bdate_range("2026-12-01", periods=25)
    bars = pd.DataFrame({"Open": 100.0, "Close": 100.0}, index=idx)
    bars.loc[idx[1], "Open"] = 104.0                  # gap up the session after the news day
    bars.loc[idx[5], "Close"] = 110.0                 # 5th session after
    m = NR.forward_moves(bars, idx[0].date().isoformat())
    assert m == {"gap_pct": 4.0, "ret_5d": 10.0, "ret_20d": 0.0}
    assert NR.forward_moves(bars, idx[-1].date().isoformat())["gap_pct"] is None   # next open not traded yet


def test_head_start_compares_with_average_stock():
    rows = [{"rating": "good", "gap_pct": 3, "ret_5d": 6, "ew_5d": 1},
            {"rating": "good", "gap_pct": -1, "ret_5d": None, "ew_5d": None},
            {"rating": "bad", "gap_pct": -2}]
    t = NR.head_start(rows).set_index("Rating")
    assert t.loc["🟢 good", "Gapped up next open"] == "1 of 2"
    assert t.loc["🟢 good", "5 days vs average stock %"] == pytest.approx(5.0)
    assert pd.isna(t.loc["🔴 bad", "20 days vs average stock %"])


def test_rate_falls_back_to_rules_when_cli_is_silent(monkeypatch):
    monkeypatch.setattr("alerts.catalyst_alerts._sectors", lambda: {})
    items = [{"symbol": "AUD", "source": "filing", "is_results": False, "category": "Resignation of auditor",
              "headline": "statutory auditor resigned", "detail": ""}]
    assert NE.rate(items, ask=lambda *a, **k: "") is False and items[0]["rating"] == "bad"
    assert NE.rate(items, ask=lambda *a, **k: "1 | routine | routine change") is True
    assert items[0]["rating"] == "routine" and items[0]["reason"] == "routine change"


def test_news_day_and_row_keep_real_results_date():
    after_close = dt.datetime(2026, 12, 11, 18, 0, tzinfo=IST)            # Fri evening
    weekend = dt.datetime(2026, 12, 13, 10, 0, tzinfo=IST)                # Sunday
    in_market = dt.datetime(2026, 12, 11, 11, 0, tzinfo=IST)
    assert NE.news_day(after_close, ()) == "2026-12-11"
    assert NE.news_day(weekend, ()) == "2026-12-11"
    assert NE.news_day(in_market, ()) == "2026-12-11"
    it = {"key": "k", "symbol": "CUPID", "source": "results", "is_results": True, "when": weekend,
          "rating": "good", "reason": "profit +45%", "headline": "Financial results filed", "url": ""}
    row = NE.to_row(it, ())
    assert row["results_date"] == "2026-12-13" and row["date"] == "2026-12-11" and row["is_results"]


def test_digest_lists_good_and_bad_and_says_when_rules_only():
    rows = [{"symbol": "A&B", "rating": "good", "reason": "profit +45%", "url": "https://x"},
            {"symbol": "C", "rating": "routine", "reason": "", "url": ""}]
    msg = NE.digest(rows, lambda s: str(s).replace("&", "&amp;"), judged=False)
    assert "🟢 <b>A&amp;B</b> profit +45%" in msg and "1 routine" in msg and "rules only" in msg
    assert "buy" not in msg.lower()


def test_track_fills_gap_returns_and_average_stock():
    idx = pd.bdate_range("2026-11-02", periods=30)
    bars = pd.DataFrame({"Open": 102.0, "Close": 100.0}, index=idx)
    closes = pd.DataFrame([{"symbol": f"U{i}", "date": d.date().isoformat(), "close": 100.0 + j}
                           for i in range(60) for j, d in enumerate(idx)])
    rows = [{"date": "2026-11-02", "symbol": "X"}, {"date": "2026-12-31", "symbol": "Y"}]
    n = NE.track(rows, dt.date(2026, 12, 14), fetch=lambda *a, **k: bars, closes=closes)
    assert n == 1 and rows[0]["gap_pct"] == 2.0 and rows[0]["ret_5d"] == 0.0
    assert rows[0]["ew_5d"] is not None and "gap_pct" not in rows[1]


def test_good_tonight_badge_only_for_newest_recent_date():
    rows = [{"date": "2026-12-11", "symbol": "cupid", "rating": "good", "reason": "profit +45%"},
            {"date": "2026-12-11", "symbol": "B", "rating": "bad", "reason": "x"},
            {"date": "2026-12-10", "symbol": "OLD", "rating": "good", "reason": "y"}]
    assert news_log.good_tonight(rows, dt.date(2026, 12, 13)) == {"CUPID": "profit +45%"}
    assert news_log.good_tonight(rows, dt.date(2026, 12, 30)) == {}


def test_filings_tab_shows_news_tracking(monkeypatch):
    from streamlit.testing.v1 import AppTest
    rows = [{"date": "2026-12-11", "symbol": "CUPID", "rating": "good", "reason": "profit +45%",
             "source": "results", "results_date": "2026-12-11", "gap_pct": 3.1, "url": ""}]
    monkeypatch.setattr("data.filings_log.load", lambda: [])
    monkeypatch.setattr("data.news_log.load", lambda: rows)

    def _app():
        from dashboard.views import filings
        filings.render()

    at = AppTest.from_function(_app)
    at.session_state["_pin_unlocked_at_my_portfolio"] = time.time()
    at.run()
    assert not at.exception, at.exception
    assert any("Gapped up next open" in d.value.columns for d in at.dataframe)
    assert any("CUPID" in d.value.get("Stock", pd.Series(dtype=str)).tolist() for d in at.dataframe)


CUPID_SAST = ("Disclosure received from the Promoter and Chairman. Disclosure under Regulation 29(2) of SEBI "
              "(Substantial Acquisition of Shares and Takeovers) Regulations for the acquisition of 9,20,000 "
              "equity shares of face value of Re. 1/- each in Open Market.")


def test_vague_filing_is_opened_and_kept_only_when_it_says_something():
    when = dt.datetime(2026, 12, 22, 17, 15, tzinfo=IST)
    filings = [{"symbol": "CUPID", "category": "General Updates", "headline": "a", "when": when, "url": "u/1.pdf"},
               {"symbol": "DULL", "category": "Updates", "headline": "b", "when": when, "url": "u/2.pdf"}]
    out = NE.open_vague(filings, set(), read=lambda u: CUPID_SAST if u == "u/1.pdf" else "Newspaper notice.")
    assert [x["symbol"] for x in out] == ["CUPID"]
    assert out[0]["facts"] == ["Promoter filing: acquisition of 9,20,000 equity shares"]
    seen = {NE._key(filings[0], "filing")}
    assert NE.open_vague(filings[:1], seen, read=lambda u: 1 / 0) == []


def test_recent_high_scorers_stay_on_the_reading_list(tmp_path, monkeypatch):
    import sqlite3

    import trade_store as store
    db = tmp_path / "s.db"
    with sqlite3.connect(db) as c:
        c.execute("CREATE TABLE daily_scores (logged_date TEXT, ticker TEXT, score REAL)")
        c.executemany("INSERT INTO daily_scores VALUES (?, ?, ?)",
                      [("2026-12-15", "CUPID.NS", 79), ("2026-12-24", "CUPID.NS", 50),
                       ("2026-12-24", "LOW.NS", 40)])
    monkeypatch.setattr(store, "_get_conn", lambda: sqlite3.connect(db))
    monkeypatch.setattr(store, "_q", lambda q: q)
    assert NE._symbols_recent("2026-12-24") == ["CUPID"]
