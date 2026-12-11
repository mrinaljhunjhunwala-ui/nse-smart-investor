"""tests/test_lab_explain_review.py — "Explain this call" (analysis/lab/explain.py) and the closed-trade
review labels (analysis/lab/review.py). Pure, offline."""
from __future__ import annotations

import pandas as pd
import pytest

from analysis.lab import books as B
from analysis.lab import costs
from analysis.lab import explain as ex
from analysis.lab import review as rv

BOOK = {b.key: b for b in B.BOOKS}
SCORE = {"total": 87, "action": "BUY", "stage": 2,
         "parts": {"trend_stage": 18.0, "rel_strength": 19.0, "high_tight": 17.0, "volume": 9.0, "momentum": 11.0},
         "reasons": ["Stage 2: price above its 200-day average, which is rising", "Averages stacked up (50 > 150 > 200 day)",
                     "Relative strength beats 92% of stocks (its industry strength 70/100 counted in)",
                     "3% below its 52-week high, 45% above its 52-week low",
                     "Up-day volume is 1.4x down-day volume (50 days)", "Risk-adjusted momentum +1.2"]}
BANK = {"roe": 16.0, "pb": 2.0, "pe": 14.0, "financial": True}
MAKER = {"roe": 22.0, "sales_yoy": 20.0, "op_yoy": 25.0, "de": 0.4, "pe": 30.0, "financial": False}


# ── explain ───────────────────────────────────────────────────────────────────

def test_all_five_answers_and_levels():
    e = ex.explain(BOOK["fade15"], SCORE, 100.0, 85.0, None, None, MAKER, False)
    assert set(e) == {k for k, _ in ex.QUESTIONS} and all(e.values())
    md = ex.to_markdown(e)
    assert all(f"**{title}**" in md for _, title in ex.QUESTIONS)
    assert e["why_now"][:3] == ["stronger than 92% of stocks, and its industry is strong (70/100) (19/20)",
                                "in an uptrend: price above its rising 200-day average with its 50, 150 and "
                                "200-day averages stacked up (18/20)", "price 3% below its 1-year high (17/20)"]
    assert "the price falls to ₹85.00, 15% below the buy price ₹100.00: the stop sells it" in e["wrong_if"]
    assert "the lab score falls below 40" in e["wrong_if"] and "the trend turns down (stage 4)" in e["wrong_if"]
    assert any("120 trading sessions" in x for x in e["wrong_if"])
    small = -costs.trade_result(100, 85, 50)["net"]   # ₹1 lakh: slot ₹5,000 = 50 shares (risk ₹1,000 / 15 = 66)
    big = -costs.trade_result(100, 85, 500)["net"]
    assert e["risk"] == [f"On ₹1 lakh: 50 shares, ₹5,000; if the stop at ₹85.00 is hit you lose about ₹{small:,.0f} "
                         f"after charges ({small / 1e3:.1f}% of the ₹1 lakh)",
                         f"On the book's ₹10 lakh: 500 shares, ₹50,000; if the stop at ₹85.00 is hit you lose about "
                         f"₹{big:,.0f} after charges ({big / 1e4:.1f}% of the ₹10 lakh)"]
    assert e["sell"][-1] == ex.NOT_A_GUARANTEE


def test_fundamentals_wording_bank_vs_company():
    bank = ex.why_now(SCORE, BANK)[-1]
    assert bank == "company numbers: Bank / NBFC / insurer: ROE 16% · P/E 14 · P/B 2.0"
    assert "Debt" not in bank and "ROCE" not in bank
    maker = ex.why_now(SCORE, MAKER)[-1]
    assert "Sales +20%" in maker and "Debt/Equity 0.4" in maker and "Bank" not in maker
    assert not any("company numbers" in x for x in ex.why_now(SCORE))


@pytest.mark.parametrize("key,entry,sl,tp,wrong,sell", [
    ("tp10", 100.0, 93.0, 110.0, "₹93.00, 7% below", "take the profit at ₹110.00 (+10%)"),
    ("lock10", 100.0, 90.0, None, "once a close is 10% up, a fall of 5% below its best close since buying",
     "lock in the gain"),
    ("hunter", 200.0, 192.0, 214.0, "5 trading sessions", "take the profit at ₹214.00 (+7%)"),
    ("control", 100.0, 96.0, 106.0, "the lab action turns AVOID or SELL", "cut the loss at ₹96.00"),
    ("fade", 100.0, None, None, "no price stop in this book", "hold while the trend lasts"),
])
def test_exit_plans_per_book(key, entry, sl, tp, wrong, sell):
    e = ex.explain(BOOK[key], SCORE, entry, sl, tp)
    assert any(wrong in x for x in e["wrong_if"]) and sell in e["sell"][0]


def test_risk_atr_book_and_no_stop_and_nan_levels():
    ctl = ex.risk(BOOK["control"], 100.0, 96.0)   # ATR from the stop: 2; ₹1 lakh slot 50 shares < 1,000 / 4
    assert ctl[0].startswith("On ₹1 lakh: 50 shares") and ctl[1].startswith("On the book's ₹10 lakh: 500 shares")
    assert ex.risk(BOOK["fade"], 100.0, None)[0].endswith("no stop, so all ₹5,000 is at risk")
    assert "is more than one slot" in ex.risk(BOOK["fade"], 9_000.0, None)[0]     # one share > ₹5,000
    e = ex.explain(BOOK["fade15"], SCORE, 100.0, float("nan"), float("nan"), 7)  # NaN levels from a table
    assert e["risk"][1].startswith("On the book's ₹10 lakh: 7 shares") and "no price stop" in e["wrong_if"][0]


def test_how_sure_uses_replay_band_and_market():
    rising = ex.sure(87, False)
    assert len(rising) == 1 and "about half (47%)" in rising[0] and "scoring 85-89 in a rising market" in rising[0]
    assert "+0.5% at 10 days" in rising[0] and "+2.2% at 60 days" in rising[0] and "before charges" in rising[0]
    assert "-0.5% at 10 days" in ex.sure(87, True)[0]
    assert len(ex.sure(87, None)) == 2                     # market unknown: both
    assert ex.sure(None, False) == ["no score recorded, so no replay odds"]
    assert [ex.band(x) for x in (95, 85, 80, 75, 50, 10)] == ["90+", "85-89", "80-84", "70-79", "40-69", "below 40"]


def test_live_record_after_20_trades():
    one = {"band": "85-89", "market": "rising", "avg_pct": 1.0, "net_pct": 3.0, "label": "right"}
    assert ex.live_record([one] * 19, 87, False) is None
    assert ex.live_record([one] * 20 + [dict(one, market="falling")], 87, False) == {
        "n": 20, "beat_pct": 100.0, "avg_excess": 2.0}
    assert "The lab's own 20 finished trades like this: 100% beat" in ex.sure(87, False, [one] * 20)[1]


def test_study_books_quote_their_own_replay_result():
    for key, yearly in (("quality", "+28.4% a year"), ("growth", "+26.9% a year"), ("rising", "+13.4% a year")):
        sure = ex.explain(BOOK[key], SCORE, 100.0)["sure"]
        assert yearly in sure[0] and "against +10.9% for the average Nifty 500 stock" in sure[0]
        assert sure[0].endswith("Past results, not a promise.") and not any("picks scoring" in x for x in sure)
    assert "held till the trend fades" in ex.sure(87, False, None, BOOK["quality"])[0]
    assert "picked again each month" in ex.sure(87, False, None, BOOK["rising"])[0]
    assert "expect less live" in ex.sure(87, False, None, BOOK["growth"])[0]
    rec = {"book": "quality", "avg_pct": 1.0, "net_pct": 4.0, "label": "right"}
    assert "The book's own 20 finished trades: 100% beat" in ex.sure(87, False, [rec] * 20, BOOK["quality"])[1]
    assert len(ex.sure(87, False, [dict(rec, book="growth")] * 20, BOOK["quality"])) == 1   # other book's trades


def test_study_books_exit_wording():
    wrong = ex.wrong_if(BOOK["quality"], 100.0, None)
    assert "it leaves the Nifty 500 list (checked on the week's last trading day)" in wrong
    assert "the trend turns down (stage 4, checked on the week's last trading day)" in wrong
    assert any("no longer among the top 10, or Nifty is under its 200-day average: sold at the next open" in x
               for x in ex.wrong_if(BOOK["rising"], 100.0, None))
    assert "picked again each month" in ex.sell(BOOK["rising"], 100.0, None, None)[0]
    assert ex.why_now(SCORE, None, {"rs_pct": 96.0, "ret_252": 120.0, "rule": "x"})[-1] == (
        "strength rank among Nifty 500 stocks 96/100, 1-year price change +120%")


def test_parse_why_and_market():
    assert ex.parse_why('Auto: {"market": "Nifty below its 200-day average (falling market)"}') == {
        "market": "Nifty below its 200-day average (falling market)"}
    assert ex.parse_why("Auto: lab app pick") is None and ex.parse_why(None) is None
    assert ex.market_of({"market": "... (rising market)"}) is False and ex.market_of(None) is None


# ── review ────────────────────────────────────────────────────────────────────

DAYS = pd.bdate_range("2026-12-01", periods=25)


def _bars(closes):
    """Daily closes from 1 Dec 2026 (business days)."""
    return pd.DataFrame({"Close": closes}, index=DAYS[:len(closes)])


def _trade(exit_, out_day=3, why="Time exit: held 20 sessions, sold at the close"):
    return {"price": 100.0, "quantity": 100, "exit_price": exit_, "timestamp": "2026-12-01T09:15:00",
            "exit_time": f"{DAYS[out_day].date().isoformat()}T15:30:00", "exit_reason": why}


def _daily(avg_change_pct, out_day=3):
    return {"2026-11-30": {"avg_stock": 100.0}, DAYS[out_day].date().isoformat(): {"avg_stock": 100 + avg_change_pct}}


@pytest.mark.parametrize("exit_,closes,avg,why,label", [
    (110.0, [101, 104, 107, 110] + [110] * 12, 1.0, None, "right"),
    (102.0, [101, 102, 101, 102] + [102] * 12, 5.0, None, "lagged"),
    (95.0, [99, 97, 96, 95] + [95] * 12, -6.0, None, "wrong market"),
    (95.0, [99, 97, 96, 95] + [95] * 12, 1.0, None, "wrong"),
    (101.0, [104, 112, 105, 101] + [101] * 12, 0.0, None, "sold too late"),
    (93.0, [99, 96, 94, 93, 95, 99], 0.0, "Stop hit at ₹93.00", "sold too early"),
    (110.0, [104, 108, 110, 112, 111, 112], 1.0, "Target hit at ₹110.00", "pending review"),
    (110.0, [104, 108, 110, 112] + [111] * 12, 1.0, "Target hit at ₹110.00", "right"),   # 10 sessions, no +5%
])
def test_review_labels(exit_, closes, avg, why, label):
    t = _trade(exit_, why=why or "Time exit: held 20 sessions, sold at the close")
    r = rv.review(t, _bars(closes), _daily(avg))
    assert r["label"] == label and r["text"].startswith(label.capitalize())
    assert r["net_pct"] == costs.trade_result(100.0, exit_, 100)["net_pct"]


def test_review_numbers_and_no_average_data():
    r = rv.review(_trade(110.0), _bars([101, 104, 107, 110] + [110] * 12), _daily(1.0))
    assert (r["stock_pct"], r["avg_pct"], r["best_pct"]) == (10.0, 1.0, 10.0)
    assert "the average stock +1.0% over the same days" in r["text"]
    assert rv.review(_trade(95.0), None, {})["label"] == "wrong"          # no prices, no average: by P&L alone
    assert rv.review(_trade(110.0), None, {})["label"] == "right"
    w = rv.with_call(r, {"score": {"total": 91}, "market": "Nifty below its 200-day average (falling market)"})
    assert (w["band"], w["market"]) == ("90+", "falling")


def test_suggestions():
    assert "Too few" in rv.suggest(["right", "wrong", rv.PENDING])[0]
    late = rv.suggest(["sold too late"] * 3 + ["right"] * 3)
    assert late == [rv._HINTS[0][1]] and "lock in profits sooner" in late[0]
    both = rv.suggest(["wrong market"] * 2 + ["wrong"] * 2 + ["right"] * 2)
    assert any("market filter" in x for x in both) and any("entry rule looks weak" in x for x in both)
    assert rv.suggest(["right"] * 4 + ["lagged", "wrong"]) == ["No clear weakness yet."]
