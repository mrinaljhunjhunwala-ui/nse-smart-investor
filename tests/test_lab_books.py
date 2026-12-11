"""tests/test_lab_books.py — the lab's ghost-trading books engine, costs, fundamentals check and
leaderboard maths (analysis/lab/books.py, costs.py, fundamentals.py, book_stats.py). Pure, offline."""
from __future__ import annotations

import datetime as dt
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
    ("control", _row("BUY", 86), None, False, True),
    ("control", _row("BUY", 86), None, True, False),            # falling market: STRONG BUY only
    ("control", _row("STRONG BUY", 90), None, True, True),
    ("control", _row("WATCH", 80), None, False, False),
    ("fade15", _row("BUY", 86), None, True, True),             # no market filter
    ("tp10", _row("BUY", 86), None, True, True),
    ("lock10", _row("STRONG BUY", 90), None, False, True),
    ("lock10", _row("WATCH", 84), None, False, False),
    ("fade15", _row("WATCH", 84, stage=3), None, False, False),
    ("fade", _row("STRONG BUY", 92), None, False, True),
    ("quality", _row("WATCH", 72), GOOD, False, True),
    ("quality", _row("WATCH", 72), None, False, False),         # no company numbers yet
    ("quality", _row("WATCH", 72), dict(GOOD, op_yoy=5.0), False, False),
    ("quality", _row("WATCH", 72, stage=3), GOOD, False, False),
    ("quality", _row("AVOID", 65), GOOD, False, False),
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
        assert "lab score" in rule


def test_quality_rule_text_and_hunter_rank():
    rule = B.entry_rule(BOOK["quality"], _row("WATCH", 72), GOOD)
    assert "ROE 22%" in rule and "sales growth 20%" in rule
    brk = _row("WATCH", 71, momentum=10, buckets=[{"bucket": "breakout"}])
    mom = _row("WATCH", 99, momentum=19)
    assert B.rank(BOOK["hunter"], brk) > B.rank(BOOK["hunter"], mom)   # breakouts first
    assert B.rank(BOOK["control"], mom) > B.rank(BOOK["control"], brk)


def test_books_have_their_own_storage():
    keys = [(b.account, b.strategy, b.orders_key) for b in B.BOOKS]
    for i in range(3):
        assert len({k[i] for k in keys}) == len(B.BOOKS)
    assert B.CONTROL.account == "Lab" and B.CONTROL.orders_key == "lab_auto_orders"
    assert all(b.max_open == 20 for b in B.BOOKS)


# ── sizing and levels ─────────────────────────────────────────────────────────

def test_sizing():
    p = B.size(B.CONTROL, 100.0, 2.0)
    assert (p["sl"], p["tp"], p["qty"]) == (96.0, 106.0, 500)   # 10,000 / 4 = 2,500, capped at ₹50,000
    assert B.size(B.CONTROL, 1000.0, 50.0)["qty"] == 50        # 10,000 / 100 = 100, cap 50,000 / 1000 = 50
    assert B.size(B.CONTROL, 100.0, None) is None              # ATR book needs an ATR
    hunter = B.size(BOOK["hunter"], 200.0)
    assert hunter["qty"] == 250 and "sl" not in hunter         # stop set at the fill
    nostop = B.size(BOOK["fade"], 300.0)
    assert nostop["qty"] == 166 and nostop["risk_rs"] is None and "No stop" in nostop["how"]
    assert B.size(BOOK["fade"], 60_000.0) is None              # one share is more than a slot


def test_sizing_risk_binds_when_stop_is_wide():
    wide = B.Book("w", "w", "", "a", "s", "o", stop_pct=0.5)
    assert B.size(wide, 100.0)["qty"] == 200                   # 10,000 / 50 = 200 < 500


def test_levels_from_fill():
    assert B.levels(BOOK["fade15"], 200.0, {}) == (170.0, None)
    assert B.levels(BOOK["hunter"], 100.0, {}) == (96.0, 107.0)
    assert B.levels(BOOK["fade"], 100.0, {}) == (None, None)
    assert B.levels(BOOK["tp10"], 100.0, {}) == (93.0, 110.0)
    assert B.levels(BOOK["lock10"], 100.0, {}) == (90.0, None)
    assert B.levels(B.CONTROL, 101.0, {"sl": 96.0, "tp": 106.0}) == (96.0, 106.0)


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


def test_trailing_stop():
    trail = B.Book("t", "t", "", "a", "s", "o", stop_pct=0.15, trail_pct=0.10)
    t = _trade(85.0)
    assert B.exit_on_bar(trail, t, _bar(118, 119, 107, 110), TUE, high_since=120.0) == (
        108.0, "Trailing stop (10% under the best close) hit at ₹108.00")
    assert B.exit_on_bar(trail, t, _bar(100, 101, 99, 100), TUE, high_since=90.0) is None   # 81 < 85: fixed stop


def test_entry_why_has_everything():
    plan = B.size(BOOK["quality"], 100.0)
    w = B.entry_why(BOOK["quality"], _row("WATCH", 72), "rule", plan, GOOD, True, TUE)
    assert w["book"] == "Quality momentum" and w["score"]["total"] == 72 and w["fundamentals"] == GOOD
    assert "falling" in w["market"] and w["sizing"]["qty"] == plan["qty"] and w["logged"] == "2026-12-08"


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
                  "op_margin": 25.0, "net_margin": 20.0, "de": 0.5, "financial": False}
    bank = fund.snapshot(_cf(), "Banking")
    assert bank == {"roe": 24.0, "pb": 2.5, "pe": 30.0, "financial": True}
    assert "Debt" not in fund.describe(bank) and "Bank" in fund.describe(bank)
    assert fund.snapshot(None, "IT") is None


@pytest.mark.parametrize("f,ok", [
    (GOOD, True),
    (dict(GOOD, roe=14.0), False),
    (dict(GOOD, sales_yoy=None), False),
    ({"roe": 13.0, "pb": 2.0, "financial": True}, True),        # bank: ROE + P/B only
    ({"roe": 13.0, "pb": 5.0, "financial": True}, False),
    ({"roe": 11.0, "pb": 2.0, "financial": True}, False),
    (None, False),
])
def test_quality_check(f, ok):
    assert fund.quality_check(f)[0] is ok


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
