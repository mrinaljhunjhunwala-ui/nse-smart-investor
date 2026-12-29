"""tests/test_lab_books.py — the lab's ghost-trading books engine, costs, fundamentals check and
leaderboard maths (analysis/lab/books.py, costs.py, fundamentals.py, book_stats.py). Pure, offline."""
from __future__ import annotations

import datetime as dt
import os
from datetime import date

import pandas as pd
import pytest

from analysis.lab import book_stats as bs
from analysis.lab import books as B
from analysis.lab import costs
from analysis.lab import fundamentals as fund

BOOK = {b.key: b for b in B.BOOKS}
TUE = dt.date(2026, 12, 8)


def _row(action="BUY", total=88, stage=2, momentum=None, buckets=()):
    parts = {"momentum": momentum} if momentum is not None else {}
    return {"ticker": "X.NS", "price": 100.0, "buckets": list(buckets),
            "score": {"total": total, "action": action, "stage": stage, "parts": parts, "reasons": ["r"]}}


GOOD = {"roe": 22.0, "sales_yoy": 20.0, "op_yoy": 25.0, "financial": False}
CUPID = {"roe": 22.0, "sales_yoy": 25.0, "op_yoy": 30.0, "op_margin_chg": 1.0, "financial": False,
         "fy_end": "2026-03-31"}


def _srow(action="BUY", total=80, stage=2, rs=95.0, ret=None, n500=True):
    """A scan row as run() marks it for the study books on a month's first trading day."""
    return dict(_row(action, total, stage), n500=n500, study={"rs_pct": rs, "ret_252": ret})


# ── costs ─────────────────────────────────────────────────────────────────────

def test_costs_by_hand():
    r = costs.trade_result(100.0, 110.0, 500)
    # buy ₹50,000: brokerage 20 + STT 50 + exchange 1.535 + SEBI 0.05 + stamp 7.5 + GST 18% of 21.585
    buy = 20 + 50 + 1.535 + 0.05 + 7.5 + 0.18 * 21.585
    # sell ₹55,000: brokerage 20 + STT 55 + exchange 1.6885 + SEBI 0.055 + DP 20 + GST 18% of 41.7435
    sell = 20 + 55 + 1.6885 + 0.055 + 20 + 0.18 * 41.7435
    assert r["charges"] == pytest.approx(buy + sell, abs=0.01)
    assert r["tax"] == pytest.approx(0.208 * (5000 - buy - sell), abs=0.01)
    assert r["net"] == pytest.approx(5000 - buy - sell, abs=0.02)   # headline: after charges, before tax


def test_costs_loss_pays_no_tax_and_small_orders_cheaper_brokerage():
    r = costs.trade_result(100.0, 90.0, 500)
    assert r["tax"] == 0 and r["net"] < r["gross"] == -5000
    assert costs._side(1_000.0, True)["brokerage"] == 5.0      # ₹1,000 order: 0.1% = ₹1, minimum ₹5
    assert costs._side(10_000.0, True)["brokerage"] == 10.0    # 0.1%, under the ₹20 cap
    assert costs._side(1_000.0, False)["dp"] == 20.0 and costs._side(1_000.0, True)["dp"] == 0


# ── entry rules ───────────────────────────────────────────────────────────────

@pytest.mark.parametrize("book,row,f,falling,ok", [
    ("quick", _row("BUY", 86), None, False, True),
    ("quick", _row("BUY", 86), None, True, False),              # falling market: STRONG BUY only
    ("quick", _row("STRONG BUY", 90), None, True, True),
    ("quick", _row("WATCH", 80), None, False, False),
    ("main", _srow("BUY", 86), None, True, True),               # the face-off winner: no market filter
    ("main", _srow("STRONG BUY", 92, stage=3), None, False, False),
    ("main", _srow("BUY", 84), None, False, False),
    ("main", _srow("BUY", 86, n500=False), None, False, False),   # Nifty 500 members only
    ("main", _row("BUY", 86), None, False, False),                # not marked by run(): not a buying day
    ("steady", dict(_srow("WATCH", 60), score=dict(_row("WATCH", 60)["score"], score3=91.0)), None, True, True),
    ("steady", dict(_srow("BUY", 90), score=dict(_row("BUY", 90)["score"], score3=84.0)), None, False, False),
    ("steady", _srow("BUY", 90), None, False, False),             # no steady-rise score (not a member)
    ("steady", dict(_srow("WATCH", 60, stage=3), score=dict(_row("WATCH", 60, stage=3)["score"], score3=95.0)),
     None, False, False),
    ("fade15", _row("BUY", 86), None, True, True),             # no market filter
    ("tp10", _row("BUY", 86), None, True, True),
    ("lock10", _row("STRONG BUY", 90), None, False, True),
    ("lock10", _row("WATCH", 84), None, False, False),
    ("fade15", _row("WATCH", 84, stage=3), None, False, False),
    ("fade", _row("STRONG BUY", 92), None, False, True),
    ("quality", _srow("WATCH", 55), CUPID, True, True),          # any action or score, no market filter
    ("quality", _srow(rs=85.0), CUPID, False, False),             # strength rank under 90
    ("quality", _srow(), dict(CUPID, op_margin_chg=-0.5), False, False),   # margin fell
    ("quality", _srow(), dict(CUPID, sales_yoy=19.0), False, False),
    ("quality", _srow(), dict(CUPID, roe=14.0), False, False),
    ("quality", _srow(stage=3), CUPID, False, False),
    ("quality", _srow(), dict(CUPID, financial=True), False, False),        # banks cannot pass
    ("quality", _srow(), None, False, False),                     # no company numbers yet
    ("quality", _srow(n500=False), CUPID, False, False),          # not a Nifty 500 member
    ("quality", _row("BUY", 80), CUPID, False, False),            # not marked by run(): not a buying day
    ("growth", _srow(stage=3, ret=120.0), {"op_yoy": 25.0, "financial": False}, False, True),   # no stage rule
    ("growth", _srow(ret=95.0), CUPID, False, False),             # price not doubled
    ("growth", _srow(ret=150.0), dict(CUPID, op_yoy=15.0), False, False),
    ("rising", _srow("WATCH", 86, stage=3, rs=None), None, False, True),
    ("rising", _srow("BUY", 86), None, True, False),              # falling market: no buys
    ("rising", _srow("BUY", 84), None, False, False),
    ("hunter", _row("WATCH", 75, momentum=17), None, False, True),
    ("hunter", _row("WATCH", 75, momentum=12), None, False, False),
    ("hunter", _row("WATCH", 75, momentum=12, buckets=[{"bucket": "breakout", "reason": "new high"}]),
     None, False, True),
    ("hunter", _row("WATCH", 65, momentum=19), None, False, False),
])
def test_entry_rules(book, row, f, falling, ok):
    rule = B.entry_rule(BOOK[book], row, f, falling)
    assert bool(rule) is ok
    if ok:
        assert B.SCORE_WORDS[BOOK[book].score_key] in rule


def test_study_rule_text_and_ranks():
    rule = B.entry_rule(BOOK["quality"], _srow(rs=96.0), CUPID)
    assert "sales growth +25% (needs +20% or more)" in rule and "ROE 22% (needs 15% or more)" in rule
    assert "operating margin change +1.0 points (needs +0.0 points or more)" in rule
    assert "strength rank among Nifty 500 stocks 96/100 (needs 90/100 or more)" in rule
    assert "1-year price change +120%" in B.entry_rule(BOOK["growth"], _srow(ret=120.0), CUPID)
    assert B.rank(BOOK["quality"], _srow(total=60, rs=99.0)) > B.rank(BOOK["quality"], _srow(total=95, rs=91.0))
    assert B.rank(BOOK["rising"], _srow(total=95, rs=91.0)) > B.rank(BOOK["rising"], _srow(total=88, rs=99.0))


def test_study_needs_recent_company_numbers():
    assert B.entry_rule(BOOK["quality"], _srow(), CUPID, day=dt.date(2026, 12, 1))
    assert B.entry_rule(BOOK["quality"], _srow(), CUPID, day=dt.date(2026, 6, 1)) is None    # FY end + 62 days
    assert B.entry_rule(BOOK["quality"], _srow(), CUPID, day=dt.date(2027, 11, 1)) is None   # 580 days: stale
    assert B.entry_rule(BOOK["quality"], _srow(), dict(CUPID, fy_end=None), day=dt.date(2026, 12, 1)) is None


def test_study_books_match_the_study_file():
    """Thresholds copied by hand from data/big_winner_rules.json: they must not drift."""
    import json
    with open(os.path.join(os.path.dirname(B.__file__), "data", "big_winner_rules.json"), encoding="utf-8") as f:
        rules = {r["id"]: r for r in json.load(f)["rules"]}
    names = {"sales_growth_pct_min": "sales_yoy", "op_profit_growth_pct_min": "op_yoy", "roe_pct_min": "roe",
             "margin_change_pts_min": "op_margin_chg", "rs_pct_min": "rs_pct", "return_252d_pct_min": "ret_252"}
    study = [b for b in B.BOOKS if b.study]
    assert {b.study for b in study} == set(rules)
    for b in study:
        r, cond = rules[b.study], rules[b.study]["entry_conditions"]
        assert b.max_open == r["N"] and b.stop_pct is None and b.target_pct is None and b.trail_pct is None
        assert dict(b.needs) == {names[k]: v for k, v in cond.items() if k in names}
        assert b.non_financial is bool(cond.get("non_financial")) and b.stage2 is (cond.get("stage") == 2)
        assert b.min_score == cond.get("lab_score_min", 0) and b.rising_only is bool(cond.get("nifty50_above_200dma"))
        assert b.rank_by == ("rs_pct" if r["rank_by"].startswith("rs_pct") else "score")
        fades = r["exit"].startswith("fade_exit")
        assert (b.fade_below == 40 and b.exit_stage4 and b.max_sessions == 120) if fades else (
            b.repick and b.fade_below is None and b.max_sessions is None)


def test_hunter_rank():
    brk = _row("WATCH", 71, momentum=10, buckets=[{"bucket": "breakout"}])
    mom = _row("WATCH", 99, momentum=19)
    assert B.rank(BOOK["hunter"], brk) > B.rank(BOOK["hunter"], mom)   # breakouts first
    assert B.rank(BOOK["quick"], mom) > B.rank(BOOK["quick"], brk)


def test_dip_book_needs_the_dip_bucket_and_score_70():
    b = BOOK["dip"]
    dip = [{"bucket": "dip", "reason": "Sharp 2-day dip"}]
    rule = B.entry_rule(b, _row("WATCH", 75, buckets=dip))
    assert rule and "dip today: Sharp 2-day dip" in rule
    assert B.entry_rule(b, _row("BUY", 75)) is None                     # no dip today
    assert B.entry_rule(b, _row("BUY", 65, buckets=dip)) is None        # score under 70
    assert B.entry_rule(b, _row("BUY", 90, stage=3, buckets=dip)) is None
    assert b.max_sessions == 5 and not b.stop_pct and not b.pit
    assert B.rank(b, _row(total=90)) > B.rank(b, _row(total=75))        # best lab score first


def test_books_have_their_own_storage():
    for keys in ({(b.account, b.strategy) for b in B.BOOKS}, {b.strategy for b in B.BOOKS},
                 {b.orders_key for b in B.BOOKS}):
        assert len(keys) == len(B.BOOKS)
    # the main "Lab" account: its old trades keep their keys (and rules) in the retired Control book
    assert (B.CONTROL.account, B.CONTROL.strategy, B.CONTROL.orders_key) == ("Lab", "Lab app auto", "lab_auto_orders")
    assert B.CONTROL.retired and B.CONTROL.stop_atr == 2.0 and B.CONTROL.max_sessions == 20
    assert B.MAIN.account == "Lab" and B.MAIN.strategy != B.CONTROL.strategy
    assert [b.key for b in B.BOOKS if b.account == "Lab"] == ["main", "control", "mine"]
    # your own picks: the main account's money and exits, their own key; the job never buys for them
    assert B.MINE.retired and B.MINE.stop_pct == 0.15 and B.MINE.fade_below == 40 and B.MINE.exit_stage4
    assert B.MINE.max_sessions == 120 and not B.MINE.pit   # fade checked every evening, any scanned stock
    assert BOOK["quick"].account == "Lab: Control (old quick-trade rule)" and BOOK["quick"].stop_atr == 2.0
    assert all(b.max_open == 20 for b in B.BOOKS if not b.pit and not b.at_close)
    assert [b.key for b in B.BOOKS if b.at_close] == ["close"] and BOOK["close"].max_open == 10   # ~₹1 lakh a trade
    assert BOOK["quality"].account == "Lab: Quality momentum"   # kept from the placeholder version


# ── sizing and levels ─────────────────────────────────────────────────────────

def test_sizing():
    p = B.size(BOOK["quick"], 100.0, 2.0)
    assert (p["sl"], p["tp"], p["qty"]) == (96.0, 106.0, 500)   # 10,000 / 4 = 2,500, capped at ₹50,000
    assert B.size(BOOK["quick"], 1000.0, 50.0)["qty"] == 50        # 10,000 / 100 = 100, cap 50,000 / 1000 = 50
    assert B.size(BOOK["quick"], 100.0, None) is None              # ATR book needs an ATR
    hunter = B.size(BOOK["hunter"], 200.0)
    assert hunter["qty"] == 250 and "sl" not in hunter         # stop set at the fill
    nostop = B.size(BOOK["fade"], 300.0)
    assert nostop["qty"] == 166 and nostop["risk_rs"] is None and "No stop" in nostop["how"]
    assert B.size(BOOK["fade"], 60_000.0) is None              # one share is more than a slot


def test_study_sizing_book_value_over_n_and_cash():
    p = B.size(BOOK["quality"], 100.0, capital=1_200_000.0)
    assert p["qty"] == 2400 and "book value ₹1,200,000 ÷ 5 = ₹240,000" in p["how"]
    p = B.size(BOOK["quality"], 100.0, capital=1_200_000.0, cash=150_000.0)
    assert p["qty"] == 1500 and "only ₹150,000 of cash is left" in p["how"]
    assert B.size(BOOK["rising"], 100.0)["qty"] == 1000            # ₹10 lakh ÷ 10


def test_cash_left_in_a_book():
    trades = pd.DataFrame([
        {"ticker": "A.NS", "status": "CLOSED", "price": 100.0, "quantity": 500, "exit_price": 110.0},
        {"ticker": "B.NS", "status": "OPEN", "price": 200.0, "quantity": 100, "exit_price": None}])
    buy = sum(costs._side(20_000.0, True).values())
    assert bs.cash(trades) == pytest.approx(1_000_000 + costs.trade_result(100, 110, 500)["net"] - 20_000 - buy)
    assert bs.cash(trades.iloc[:0]) == 1_000_000


def test_sizing_risk_binds_when_stop_is_wide():
    wide = B.Book("w", "w", "", "a", "s", "o", stop_pct=0.5)
    assert B.size(wide, 100.0)["qty"] == 200                   # 10,000 / 50 = 200 < 500


def test_levels_from_fill():
    assert B.levels(BOOK["fade15"], 200.0, {}) == (170.0, None)
    assert B.levels(BOOK["hunter"], 100.0, {}) == (96.0, 107.0)
    assert B.levels(BOOK["fade"], 100.0, {}) == (None, None)
    assert B.levels(BOOK["tp10"], 100.0, {}) == (93.0, 110.0)
    assert B.levels(BOOK["lock10"], 100.0, {}) == (90.0, None)
    assert B.levels(BOOK["quick"], 101.0, {"sl": 96.0, "tp": 106.0}) == (96.0, 106.0)


# ── exits ─────────────────────────────────────────────────────────────────────

def _trade(sl=None, tp=None, days=1):
    return {"sl": sl, "tp": tp, "timestamp": f"{(TUE - dt.timedelta(days=days)).isoformat()}T09:15:00"}


def _bar(o=100.0, h=101.0, lo=99.0, c=100.0):
    return {"Open": o, "High": h, "Low": lo, "Close": c}


@pytest.mark.parametrize("book,trade,bar,score,price,why", [
    ("fade15", _trade(85.0), _bar(80, 82, 78, 81), None, 80.0, "Gapped below the stop"),
    ("fade15", _trade(85.0), _bar(90, 91, 84, 86), None, 85.0, "Stop hit"),
    ("fade15", _trade(85.0), _bar(), {"total": 38, "stage": 2}, 100.0, "Score faded to 38"),
    ("fade15", _trade(85.0), _bar(), {"total": 60, "stage": 4}, 100.0, "stage 4"),
    ("fade15", _trade(85.0), _bar(), {"total": 60, "stage": 2, "action": "AVOID"}, None, None),
    ("fade15", _trade(85.0, days=200), _bar(), {"total": 90, "stage": 2}, 100.0, "120 sessions"),
    ("fade", _trade(), _bar(60, 62, 55, 58), {"total": 45, "stage": 3}, None, None),   # no stop: holds
    ("hunter", _trade(96.0, 107.0), _bar(100, 108, 99, 106), None, 107.0, "Target hit"),
    ("hunter", _trade(96.0, 107.0), _bar(110, 112, 109, 111), None, 110.0, "Gapped above the target"),
    ("hunter", _trade(96.0, 107.0, days=7), _bar(), None, 100.0, "5 sessions"),
    ("hunter", _trade(96.0, 107.0, days=3), _bar(), None, None, None),
    ("control", _trade(95.0, 110.0), _bar(), {"total": 50, "action": "SELL"}, 100.0, "turned SELL"),
])
def test_exit_rules(book, trade, bar, score, price, why):
    hit = B.exit_on_bar(BOOK[book], trade, bar, TUE, score)
    if price is None:
        assert hit is None
    else:
        assert hit[0] == price and why in hit[1]


def test_take_profit_at_10():
    t = dict(_trade(93.0, 110.0), price=100.0)
    assert B.exit_on_bar(BOOK["tp10"], t, _bar(104, 111, 103, 109), TUE) == (110.0, "Target hit at ₹110.00")
    assert B.exit_on_bar(BOOK["tp10"], t, _bar(95, 96, 92, 94), TUE) == (93.0, "Stop hit at ₹93.00")
    assert B.exit_on_bar(BOOK["tp10"], dict(t, timestamp="2026-09-01T09:15:00"), _bar(), TUE)[1].startswith(
        "Time exit: held 60 sessions")


def test_lock_in_after_10():
    t = dict(_trade(90.0), price=100.0)
    book = BOOK["lock10"]
    # best close only +8%: no trailing stop yet, a 7% dip from the best is held
    assert B.exit_on_bar(book, t, _bar(101, 102, 99, 100), TUE, {"total": 30, "stage": 4}, high_since=108.0) is None
    # best close +15% (115): trailing stop 5% under it = 109.25
    assert B.exit_on_bar(book, t, _bar(112, 113, 109, 110), TUE, high_since=115.0) == (
        109.25, "Trailing stop (5% under the best close) hit at ₹109.25")
    assert B.exit_on_bar(book, t, _bar(88, 89, 85, 86), TUE, high_since=104.0) == (
        88.0, "Gapped below the stop ₹90.00: sold at the open ₹88.00")   # the hard stop works all along


def test_study_exits_weekly_and_nifty500():
    book, t = BOOK["quality"], dict(_trade(), price=100.0)
    faded = {"total": 30, "stage": 2}
    assert B.exit_on_bar(book, t, _bar(), TUE, faded, week_end=False) is None       # mid-week: wait
    assert B.exit_on_bar(book, t, _bar(), TUE, faded)[1].startswith("Score faded to 30")
    assert B.exit_on_bar(book, t, _bar(), TUE, {"total": 70, "stage": 4})[1].startswith("Trend turned")
    assert B.exit_on_bar(book, t, _bar(), TUE, {"total": 70, "stage": 2}, member=False) == (
        100.0, "Left the Nifty 500 list: sold at the close")
    assert B.exit_on_bar(book, t, _bar(), TUE, {"total": 70, "stage": 2}, week_end=False, member=False) is None
    old = dict(t, timestamp="2026-05-01T09:15:00")                                   # 120 sessions: any day
    assert B.exit_on_bar(book, old, _bar(), TUE, None, week_end=False)[1].startswith("Time exit: held 120")
    assert B.exit_on_bar(book, t, _bar(50, 51, 40, 45), TUE) is None                # no stop at all
    assert B.exit_on_bar(BOOK["rising"], t, _bar(), TUE, faded, member=False) is None   # sold by the re-pick


def test_main_account_is_the_faceoff_winner():
    """The 13 Dec face-off book: 10 slots of book value / 10, 15% stop daily, fade + Nifty 500 weekly."""
    m = B.MAIN
    assert (m.min_score, m.max_open, m.stop_pct, m.fade_below, m.max_sessions) == (85, 10, 0.15, 40, 120)
    assert m.weekly and m.pit and m.exit_stage4 and not m.falling_strong_only and not m.study
    p = B.size(m, 100.0, capital=1_200_000.0)
    assert p["qty"] == 1200 and p["how"].startswith("One slot: book value ₹1,200,000 ÷ 10 = ₹120,000")
    assert "risks about ₹18,000" in p["how"]
    assert B.size(m, 100.0, capital=1_200_000.0, cash=50_000.0)["qty"] == 500   # never more than the cash left
    t = dict(_trade(85.0), price=100.0)
    assert B.exit_on_bar(m, t, _bar(), TUE, {"total": 30, "stage": 2}, week_end=False) is None
    assert B.exit_on_bar(m, t, _bar(), TUE, {"total": 30, "stage": 2})[1].startswith("Score faded to 30")
    assert B.exit_on_bar(m, t, _bar(90, 91, 84, 86), TUE, week_end=False) == (85.0, "Stop hit at ₹85.00")
    assert B.exit_on_bar(m, t, _bar(), TUE, {"total": 90, "stage": 2}, member=False)[1].startswith("Left the Nifty")


def test_steady_rise_book_uses_its_own_score():
    st = BOOK["steady"]
    assert st.weekly and st.score_key == "score3" and st.max_open == 10 and st.stop_pct == 0.15
    row = dict(_srow("WATCH", 60), score=dict(_row("WATCH", 60)["score"], score3=91.0))
    assert B.entry_rule(st, row, None).startswith("steady-rise score 91 (needs 85+)")
    hi, lo = (dict(row, score=dict(row["score"], score3=v)) for v in (99.0, 86.0))
    assert B.rank(st, hi) > B.rank(st, lo)
    t = dict(_trade(85.0), price=100.0)
    assert B.exit_on_bar(st, t, _bar(), TUE, {"total": 90, "score3": 35.0, "stage": 2}) == (
        100.0, "Steady-rise score faded to 35/100 (below 40): sold at the close")
    assert B.exit_on_bar(st, t, _bar(), TUE, {"total": 30, "score3": 70.0, "stage": 2}) is None   # lab score: no


def test_long_climb_book_uses_its_own_score():
    cb = BOOK["climb"]
    assert cb.weekly and cb.score_key == "climb" and cb.max_open == 10 and cb.stop_pct == 0.15 and cb.fade_below == 40
    row = dict(_srow("WATCH", 60), score=dict(_row("WATCH", 60)["score"], climb=91.0))
    assert B.entry_rule(cb, row, None).startswith("long-climb score 91 (needs 85+)")
    assert B.entry_rule(cb, dict(row, score=dict(row["score"], climb=84.0)), None) is None
    assert B.entry_rule(cb, dict(row, score=dict(row["score"], stage=3)), None) is None
    assert B.entry_rule(cb, _srow("BUY", 90), None) is None                       # no long-climb score
    t = dict(_trade(85.0), price=100.0)
    assert B.exit_on_bar(cb, t, _bar(), TUE, {"total": 90, "climb": 35.0, "stage": 2}) == (
        100.0, "Long-climb score faded to 35/100 (below 40): sold at the close")
    assert B.exit_on_bar(cb, t, _bar(), TUE, {"total": 30, "climb": 70.0, "stage": 2}) is None
    from analysis.lab.explain import explain
    said = " ".join(x for part in explain(cb, row["score"], 100.0).values() for x in part)
    assert "long-climb score 91/100" in said and "How long to hold" not in said


def test_trailing_stop():
    trail = B.Book("t", "t", "", "a", "s", "o", stop_pct=0.15, trail_pct=0.10)
    t = _trade(85.0)
    assert B.exit_on_bar(trail, t, _bar(118, 119, 107, 110), TUE, high_since=120.0) == (
        108.0, "Trailing stop (10% under the best close) hit at ₹108.00")
    assert B.exit_on_bar(trail, t, _bar(100, 101, 99, 100), TUE, high_since=90.0) is None   # 81 < 85: fixed stop


def test_entry_why_has_everything():
    plan = B.size(BOOK["quality"], 100.0)
    w = B.entry_why(BOOK["quality"], _srow("WATCH", 72, ret=40.0), "rule", plan, CUPID, True, TUE)
    assert w["book"] == "Quality momentum (Cupid-type)" and w["score"]["total"] == 72 and w["fundamentals"] == CUPID
    assert "falling" in w["market"] and w["sizing"]["qty"] == plan["qty"] and w["logged"] == "2026-12-08"
    assert w["study"] == {"rs_pct": 95.0, "ret_252": 40.0, "rule": "cupid_type_v1"}
    assert "study" not in B.entry_why(BOOK["fade"], _row(), "rule", plan, None, False, TUE)


# ── fundamentals ──────────────────────────────────────────────────────────────

def _cf(**ratio):
    from analysis.fundamentals.models import (BalanceSheet, CompanyFundamentals, FiscalPeriod,
                                              IncomeStatement, RatioSnapshot)

    def per(y):
        return FiscalPeriod(period_end=date(y, 3, 31), fiscal_year=y, period_type="annual")
    return CompanyFundamentals(
        symbol="X.NS", company_name="X Ltd",
        income_statements=[IncomeStatement(period=per(2026), revenue=120.0, operating_income=30.0, net_income=24.0),
                           IncomeStatement(period=per(2025), revenue=100.0, operating_income=20.0, net_income=20.0)],
        balance_sheets=[BalanceSheet(period=per(2026), total_equity=100.0, total_debt=50.0),
                        BalanceSheet(period=per(2025), total_equity=100.0, total_debt=40.0)],
        ratios=RatioSnapshot(**({"pe": 30.0, "pb": 2.5} | ratio)))


def test_snapshot_and_banks_never_get_roce_or_leverage():
    it = fund.snapshot(_cf(), "IT")
    assert it == {"roe": 24.0, "pb": 2.5, "pe": 30.0, "sales_yoy": 20.0, "op_yoy": 50.0, "np_yoy": 20.0,
                  "op_margin": 25.0, "op_margin_chg": 5.0, "net_margin": 20.0, "de": 0.5,
                  "fy_end": "2026-03-31", "financial": False}
    bank = fund.snapshot(_cf(), "Banking")
    assert bank == {"roe": 24.0, "pb": 2.5, "pe": 30.0, "fy_end": "2026-03-31", "financial": True}
    assert "Debt" not in fund.describe(bank) and "Bank" in fund.describe(bank)
    assert fund.snapshot(None, "IT") is None


@pytest.mark.parametrize("day,ok", [(date(2026, 6, 29), True), (date(2026, 6, 28), False),
                                    (date(2027, 10, 27), True), (date(2027, 10, 28), False)])
def test_company_numbers_usable_90_to_575_days(day, ok):
    assert fund.usable({"fy_end": "2026-03-31"}, day) is ok
    assert fund.usable({}, day) is False and fund.usable(None, day) is False


# ── leaderboard maths ─────────────────────────────────────────────────────────

def test_avg_stock_index_and_rerun_same_day():
    d1, d2 = dt.date(2026, 12, 7), dt.date(2026, 12, 8)
    s = bs.avg_stock_step(None, {"A": 100.0, "B": 50.0}, d1)
    assert s["level"] == 100.0
    s = bs.avg_stock_step(s, {"A": 110.0, "B": 50.0, "C": 9.0, "D": 1.0}, d2)
    assert s["level"] == pytest.approx(105.0)
    again = bs.avg_stock_step(s, {"A": 110.0, "B": 50.0}, d2)   # same day again: not compounded twice
    assert again["level"] == pytest.approx(105.0)
    split = bs.avg_stock_step(again, {"A": 330.0, "B": 55.0}, dt.date(2026, 12, 9))   # A: a 3-for-1 bonus
    assert split["level"] == pytest.approx(105.0 * 1.10)


def test_summary_numbers():
    trades = pd.DataFrame([
        {"ticker": "A.NS", "status": "CLOSED", "price": 100.0, "quantity": 500, "exit_price": 110.0,
         "timestamp": "2026-12-02T09:15:00", "exit_time": "2026-12-04T15:30:00"},
        {"ticker": "B.NS", "status": "OPEN", "price": 200.0, "quantity": 100, "exit_price": None,
         "timestamp": "2026-12-03T09:15:00", "exit_time": None},
    ])
    daily = {"2026-11-28": {"books": {"x": 1_000_000.0}, "avg_stock": 100.0},
             "2026-12-01": {"books": {"x": 1_000_000.0}, "avg_stock": 101.0},
             "2026-12-04": {"books": {"x": 1_002_000.0}, "avg_stock": 103.0}}
    s = bs.summary("x", trades, {"B.NS": 210.0}, daily, dt.date(2026, 12, 4))
    closed = costs.trade_result(100, 110, 500)["net"]
    open_ = costs.trade_result(200, 210, 100)["net"]
    assert s["equity"] == pytest.approx(1_000_000 + closed + open_)
    assert (s["open"], s["closed"], s["win_rate"]) == (1, 1, 100.0)
    assert s["month_pct"] == pytest.approx((closed + open_) / 1_000_000 * 100)
    assert s["avg_stock_month_pct"] == pytest.approx(3.0)
    assert s["since"] == "2026-11-28" and s["avg_stock_since_pct"] == pytest.approx(3.0)
    assert s["vs_avg_per_trade"] == pytest.approx(10.0 - (103 / 101 - 1) * 100)
    tax = costs.trade_result(100, 110, 500)["tax"] + costs.trade_result(200, 210, 100)["tax"]
    assert s["tax_est"] == pytest.approx(tax) and tax > 0   # shown apart, not taken off equity


def test_summary_empty_book():
    s = bs.summary("x", pd.DataFrame(), {}, {}, dt.date(2026, 12, 4))
    assert s["equity"] == B.CAPITAL and s["closed"] == 0 and s["win_rate"] is None and s["month_pct"] == 0


def test_blend_book_buys_90_plus_in_an_uptrend_and_fades_below_50():
    """HIGH_BAR_2026-12 (c): main 0-90 score + the lab's 52-week part (0-20); buy 90+ and stage 2."""
    bl = BOOK["blend"]
    assert bl.weekly and bl.score_key == "blend" and bl.max_open == 10 and bl.stop_pct == 0.15
    assert bl.account == "Lab: Blend: main + 52-week + high bar" and not bl.retired
    row = dict(_srow("WATCH", 60), score=dict(_row("WATCH", 60)["score"], blend=92.0))
    assert B.entry_rule(bl, row, None).startswith("main + 52-week score 92 (needs 90+)")
    assert B.entry_rule(bl, dict(row, score=dict(row["score"], blend=89.0)), None) is None
    assert B.entry_rule(bl, dict(row, score=dict(row["score"], stage=3)), None) is None
    assert B.entry_rule(bl, dict(row, score=dict(_row("WATCH", 60)["score"])), None) is None   # no main score
    t = dict(_trade(85.0), price=100.0)
    assert B.exit_on_bar(bl, t, _bar(), TUE, {"total": 90, "blend": 45.0, "stage": 2}) == (
        100.0, "Main + 52-week score faded to 45/110 (below 50): sold at the close")
    assert B.exit_on_bar(bl, t, _bar(), TUE, {"total": 30, "blend": 70.0, "stage": 2}) is None
