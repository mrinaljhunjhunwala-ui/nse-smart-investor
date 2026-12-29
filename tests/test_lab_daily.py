"""tests/test_lab_daily.py — the lab app's daily VM job (scripts/lab_daily.py). Offline, tmp SQLite."""
from __future__ import annotations

import datetime as dt
import socket
import sqlite3

import pandas as pd
import pytest

import trade_store
from scripts import lab_daily as ld

MON, TUE = dt.date(2026, 12, 7), dt.date(2026, 12, 8)
# the old quick-trade rule (2×ATR stop / 3×ATR target / 20 sessions) now runs in its own ghost book
QUICK = next(b for b in ld.B.BOOKS if b.key == "quick")
ACCOUNT, STRATEGY, ORDERS_KEY = QUICK.account, QUICK.strategy, QUICK.orders_key


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    def _blocked(*a, **k):
        raise OSError("network blocked")
    monkeypatch.setattr(socket.socket, "connect", _blocked)
    monkeypatch.setattr(socket, "create_connection", _blocked)
    monkeypatch.setattr(trade_store, "_SQLITE_PATH", str(tmp_path / "trades.db"))
    monkeypatch.setattr(trade_store, "_database_url", lambda: None)
    monkeypatch.delenv("LAB_MODE", raising=False)
    from analysis import verdict_ledger as vl
    monkeypatch.setattr(vl, "_regime_at_log", lambda as_of: None)
    monkeypatch.setattr(vl, "_breadth_shadow", lambda: (None, None))
    monkeypatch.setattr(vl, "backfill_returns", lambda **k: {"updated": 0})
    trade_store.ensure_schema()
    trade_store.open_trade("MAIN.NS", 100, 1, 90, 120)
    from lab_app import common
    common.enable_lab_storage()   # everything below writes lab storage
    return tmp_path


def _bars(last: dt.date, o=100.0, h=101.0, lo=99.0, c=100.0, n=30):
    idx = pd.bdate_range(end=last, periods=n)
    df = pd.DataFrame({"Open": 100.0, "High": 101.0, "Low": 99.0, "Close": 100.0, "Volume": 1e5}, index=idx)
    df.iloc[-1] = [o, h, lo, c, 1e5]
    return df


def _row(t, action, total, buckets=()):
    return {"ticker": t, "price": 100.0, "buckets": list(buckets),
            "score": {"total": total, "action": action, "stage": 2, "reasons": ["x"]}}


def _scan(rows):
    return lambda: {"rows": rows, "error": None}


def _orders():
    return trade_store.kv_get(ORDERS_KEY, [], user_id=ld.KV_USER) or []


def test_orders_only_for_buys_within_cap():
    rows = [_row(f"S{i}.NS", "BUY", 60 + i) for i in range(24)] + [
        _row("W.NS", "WATCH", 99), _row("A.NS", "AVOID", 99)]
    out = ld.run(today=MON, history_fn=lambda t: _bars(MON), scan_fn=_scan(rows))
    assert out["orders"] == {"quick": 20, "fade15": 0, "fade": 0, "dip": 0, "close": 0, "hunter": 0, "tp10": 0,
                             "lock10": 0}
    got = {o["ticker"] for o in _orders()}
    assert got == {f"S{i}.NS" for i in range(4, 24)}   # best scores first, 20 at most
    o = _orders()[0]
    assert o["sl"] < 100 < o["tp"] and o["qty"] >= 1 and o["reason"].startswith("Auto: Control")
    assert "action BUY" in o["why"]["rule"] and o["why"]["sizing"]["qty"] == o["qty"]
    # re-run same day: no duplicates, calls deduped by the ledger
    again = ld.run(today=MON, history_fn=lambda t: _bars(MON), scan_fn=_scan(rows))
    assert again["orders"]["quick"] == 0 and again["calls"] == 0 and len(_orders()) == 20


def _place(ticker="X.NS"):
    ld.run(today=MON, history_fn=lambda t: _bars(MON), scan_fn=_scan([_row(ticker, "BUY", 80)]))
    return _orders()[0]


@pytest.mark.parametrize("bar,exit_px,status", [
    ({"o": 101.0, "h": 102.0, "lo": 100.5, "c": 101.5}, None, "OPEN"),          # fill at open, hold
    ({"o": 90.0, "h": 92.0, "lo": 89.0, "c": 91.0}, 90.0, "CLOSED"),            # gap through stop
])
def test_fill_at_open(bar, exit_px, status):
    o = _place()
    if exit_px:
        assert exit_px <= o["sl"]
    ld.run(today=TUE, history_fn=lambda t: _bars(TUE, **bar), scan_fn=_scan([]))
    df = trade_store.load_by_account(ACCOUNT)
    assert len(df) == 1 and float(df["price"].iloc[0]) == bar["o"] and df["status"].iloc[0] == status
    if exit_px:
        assert float(df["exit_price"].iloc[0]) == exit_px
    assert _orders() == []


def _open_trade(days_ago=1):
    entered = TUE - dt.timedelta(days=days_ago)
    return trade_store.open_trade("Y.NS", 100.0, 10, 95.0, 110.0, account=ACCOUNT,
                                  strategy=STRATEGY, timestamp=f"{entered.isoformat()}T09:15:00")


@pytest.mark.parametrize("bar,action,days,price,why", [
    ({"o": 94.0, "h": 96, "lo": 93, "c": 95.5}, "BUY", 1, 94.0, "Gapped below"),
    ({"o": 99.0, "h": 100, "lo": 94, "c": 96}, "BUY", 1, 95.0, "Stop hit"),
    ({"o": 104.0, "h": 111, "lo": 103, "c": 108}, "BUY", 1, 110.0, "Target hit"),
    ({"o": 100.0, "h": 101, "lo": 99, "c": 100.5}, "BUY", 35, 100.5, "Time exit"),
    ({"o": 100.0, "h": 101, "lo": 99, "c": 99.5}, "AVOID", 1, 99.5, "turned AVOID"),
    ({"o": 100.0, "h": 101, "lo": 99, "c": 99.5}, "BUY", 1, None, None),
])
def test_exits(bar, action, days, price, why):
    _open_trade(days)
    ld.run(today=TUE, history_fn=lambda t: _bars(TUE, **bar), scan_fn=_scan([_row("Y.NS", action, 50)]))
    t = trade_store.load_by_account(ACCOUNT).iloc[0]
    if price is None:
        assert t["status"] == "OPEN"
    else:
        assert t["status"] == "CLOSED" and float(t["exit_price"]) == price and why in t["exit_reason"]


def test_held_ticker_skipped_and_hand_trades_left_alone():
    trade_store.open_trade("Y.NS", 100.0, 1, 50.0, 200.0, account=ACCOUNT, strategy="Lab score")
    ld.run(today=MON, history_fn=lambda t: _bars(MON, lo=40), scan_fn=_scan([_row("Y.NS", "AVOID", 90)]))
    assert trade_store.load_by_account(ACCOUNT)["status"].tolist() == ["OPEN"]
    ld.run(today=MON, history_fn=lambda t: _bars(MON), scan_fn=_scan([_row("Y.NS", "BUY", 90)]))
    assert _orders() == []


def test_watchlist_buckets_logged_and_main_untouched(_env):
    rows = [_row("B.NS", "BUY", 80, [{"bucket": "breakout", "reason": "new high"}]),
            _row("D.NS", "AVOID", 20, [{"bucket": "breakdown", "reason": "lost support"}])]
    ld.run(today=MON, history_fn=lambda t: _bars(MON), scan_fn=_scan(rows))
    with sqlite3.connect(str(_env / "lab_trades.db")) as con:
        got = con.execute("SELECT v.ticker, v.source, t.tag FROM verdict_log v JOIN verdict_signal_tags t "
                          "ON t.verdict_log_id = v.id ORDER BY v.ticker").fetchall()
    assert got == [("B.NS", ld.WATCH_SOURCE, "tw:breakout"), ("D.NS", ld.WATCH_SOURCE, "tw:breakdown")]
    with sqlite3.connect(str(_env / "trades.db")) as con:
        assert [r[0] for r in con.execute("SELECT ticker FROM trades")] == ["MAIN.NS"]
        has_log = con.execute("SELECT name FROM sqlite_master WHERE name='verdict_log'").fetchone()
        assert not has_log or not con.execute("SELECT 1 FROM verdict_log").fetchone()
        kv = con.execute("SELECT name FROM sqlite_master WHERE name LIKE '%kv%'").fetchone()
        if kv:
            assert not con.execute(f"SELECT 1 FROM {kv[0]} WHERE key = ?", (ld.ORDERS_KEY,)).fetchone()


def test_non_trading_day_noop():
    sat = dt.date(2026, 12, 12)
    out = ld.run(today=sat, history_fn=lambda t: _bars(MON), scan_fn=_scan([_row("X.NS", "BUY", 90)]))
    assert out.get("skipped") and _orders() == []


def test_today_is_ist(monkeypatch):
    from lab_app import common

    class _Fake(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return dt.datetime(2026, 12, 10, 20, 0, tzinfo=dt.timezone.utc).astimezone(tz)
    monkeypatch.setattr(common._dt, "datetime", _Fake)
    assert common.today_ist() == dt.date(2026, 12, 11)


def test_falling_market_only_strong_buys():
    """Nifty below its 200-day average: only STRONG BUY gets an order (10-year replay, 11 Dec 2026)."""
    def hist(t):
        if t == "^NSEI":
            idx = pd.bdate_range(end=MON, periods=250)
            close = pd.Series(range(500, 250, -1), index=idx, dtype=float)   # steady fall
            return pd.DataFrame({"Open": close, "High": close, "Low": close, "Close": close, "Volume": 1e5})
        return _bars(MON)
    rows = [_row("B.NS", "BUY", 86), _row("SB.NS", "STRONG BUY", 90)]
    out = ld.run(today=MON, history_fn=hist, scan_fn=_scan(rows))
    assert out["market_falling"] is True and out["orders"]["quick"] == 1
    assert {o["ticker"] for o in _orders()} == {"SB.NS"}
    assert out["orders"]["fade15"] == 2   # the hold-till-fade books have no market filter


def test_scan_saved_for_the_pages(monkeypatch):
    """The job saves its scan in lab kv; the pages read it while it is at most 4 days old."""
    from lab_app import common
    rows = [_row("B.NS", "BUY", 86)]
    out = ld.run(today=MON, history_fn=lambda t: _bars(MON), scan_fn=_scan(rows))
    assert out["saved"] is True and out["scanned"] == 1
    monkeypatch.setattr(common, "today_ist", lambda: MON + dt.timedelta(days=4))
    assert common.saved_scan() == {"rows": rows, "error": None, "as_of": MON.isoformat(),
                                   "market_falling": ld.market_falling(lambda t: _bars(MON))}
    monkeypatch.setattr(common, "today_ist", lambda: MON + dt.timedelta(days=5))
    assert common.saved_scan() is None
    assert common.save_scan({"rows": []}, TUE) is False   # an empty scan never replaces a good one


# ── ghost-trading books (analysis/lab/books.py) ───────────────────────────────

GOOD = {"roe": 22.0, "sales_yoy": 20.0, "op_yoy": 25.0, "financial": False}


def _brow(t, action, total, momentum):
    r = _row(t, action, total)
    r["score"]["parts"] = {"momentum": momentum, "trend_stage": 18.0}
    return r


def _book_trades(key):
    from analysis.lab.books import BOOKS
    b = next(b for b in BOOKS if b.key == key)
    df = trade_store.load_by_account(b.account)
    assert set(df["strategy"]) <= {b.strategy}
    return df


def test_books_run_side_by_side():
    import json

    from analysis.lab import book_stats as bs
    from analysis.lab.fundamentals import FUND_KEY
    trade_store.kv_set(FUND_KEY, {"as_of": "2026-12-05", "rows": {"Q.NS": GOOD}}, user_id=ld.KV_USER)
    rows = [_brow("F.NS", "STRONG BUY", 92, 10.0), _brow("Q.NS", "WATCH", 75, 17.0)]
    out = ld.run(today=MON, history_fn=lambda t: _bars(MON), scan_fn=_scan(rows))
    assert out["orders"] == {"quick": 1, "fade15": 1, "fade": 1, "dip": 0, "close": 0, "hunter": 1, "tp10": 1,
                             "lock10": 1}

    ld.run(today=TUE, history_fn=lambda t: _bars(TUE), scan_fn=_scan(rows))   # all fill at the 100 open
    got = {k: _book_trades(k) for k in ("quick", "fade15", "fade", "hunter", "tp10", "lock10")}
    assert {k: (df["ticker"].tolist(), df["sl"].tolist(), df["tp"].tolist()) for k, df in got.items()} == {
        "quick": (["F.NS"], [96.0], [106.0]),          # 2×ATR / 3×ATR from the logged close
        "fade15": (["F.NS"], [85.0], [None]),          # 15% under the actual fill
        "fade": (["F.NS"], [None], [None]),
        "hunter": (["Q.NS"], [96.0], [107.0]),
        "tp10": (["F.NS"], [93.0], [110.0]),
        "lock10": (["F.NS"], [90.0], [None]),
    }
    why = json.loads(got["hunter"]["reason"].iloc[0][len("Auto: "):])
    assert why["book"] == "Weekly 7% hunter" and "momentum 17/20" in why["rule"] and why["fundamentals"] == GOOD
    assert why["filled"] == {"date": TUE.isoformat(), "price": 100.0} and why["sizing"]["sl"] == 96.0
    assert why["score"]["parts"]["momentum"] == 17.0 and "rising market" in why["market"]
    assert "shares" in why["sizing"]["how"] and why["logged"] == MON.isoformat()

    daily = trade_store.kv_get(bs.DAILY_KEY, {}, user_id=ld.KV_USER)
    assert set(daily) == {MON.isoformat(), TUE.isoformat()}
    eq = daily[TUE.isoformat()]["books"]
    assert set(eq) == {b.key for b in ld.B.BOOKS}
    assert all(990_000 < eq[k] < 1_000_000 for k in got)   # flat prices: down by the charges only
    assert eq["quality"] == eq["growth"] == eq["rising"] == eq["main"] == 1_000_000   # not their buying day
    assert daily[TUE.isoformat()]["avg_stock"] == 100.0


def test_fade_exit_only_in_its_book():
    """Score 38: the hold-till-fade books sell, the old quick-trade rule holds (its rule is the lab action)."""
    rows = [_brow("F.NS", "STRONG BUY", 92, 10.0)]
    ld.run(today=MON, history_fn=lambda t: _bars(MON), scan_fn=_scan(rows))
    ld.run(today=TUE, history_fn=lambda t: _bars(TUE), scan_fn=_scan([_brow("F.NS", "WATCH", 38, 5.0)]))
    assert _book_trades("quick")["status"].tolist() == ["OPEN"]
    for k in ("fade15", "fade"):
        t = _book_trades(k).iloc[0]
        assert t["status"] == "CLOSED" and "Score faded to 38" in t["exit_reason"] and t["exit_price"] == 100.0


def test_old_order_without_reasons_still_fills():
    """The main account's pending old-rule orders (kv lab_auto_orders) still fill after the switch."""
    trade_store.kv_set(ld.B.CONTROL.orders_key, [{"ticker": "OLD.NS", "logged_date": MON.isoformat(),
                                                  "ref_close": 100.0, "qty": 5, "sl": 96.0, "tp": 106.0,
                                                  "reason": "Auto: lab app pick (score 80, stage 2)"}],
                       user_id=ld.KV_USER)
    ld.run(today=TUE, history_fn=lambda t: _bars(TUE), scan_fn=_scan([]))
    t = trade_store.load_by_account("Lab").iloc[0]
    assert t["reason"] == "Auto: lab app pick (score 80, stage 2)" and t["status"] == "OPEN"
    assert t["strategy"] == "Lab app auto"


def test_no_scan_leaves_equity_alone():
    from analysis.lab import book_stats as bs
    assert ld.record_equity(MON, []) == {}
    assert trade_store.kv_get(bs.DAILY_KEY, None, user_id=ld.KV_USER) is None


def _cf():
    from analysis.fundamentals.models import (BalanceSheet, CompanyFundamentals, FiscalPeriod,
                                              IncomeStatement)

    def per(y):
        return FiscalPeriod(period_end=dt.date(y, 3, 31), fiscal_year=y, period_type="annual")
    return CompanyFundamentals(
        symbol="X.NS", income_statements=[IncomeStatement(period=per(2026), revenue=120.0, net_income=24.0),
                                          IncomeStatement(period=per(2025), revenue=100.0, net_income=20.0)],
        balance_sheets=[BalanceSheet(period=per(2026), total_equity=100.0)])


def test_weekly_fundamentals_job():
    from analysis.lab.fundamentals import FUND_KEY
    from scripts import lab_fundamentals as lf

    class Svc:
        def __init__(self, bad=()):
            self.bad = bad

        def get_fundamentals(self, t):
            if self.bad == "all" or t in self.bad:
                raise RuntimeError("blocked")
            return _cf()

    def rows():
        return trade_store.kv_get(FUND_KEY, {}, user_id=lf.KV_USER)["rows"]
    assert lf.run(tickers=["AAA.NS", "BBB.NS"], service=Svc(), today=MON)["updated"] == 2
    assert rows()["AAA.NS"]["roe"] == 24.0 and rows()["AAA.NS"]["as_of"] == MON.isoformat()
    lf.run(tickers=["AAA.NS"], service=Svc(bad={"AAA.NS"}), today=TUE)
    assert rows()["AAA.NS"]["as_of"] == MON.isoformat()   # a failed stock keeps last week's numbers
    out = lf.run(tickers=[f"Z{i}.NS" for i in range(15)], service=Svc(bad="all"), today=TUE)
    assert out["stopped_early"] and out["tried"] == lf.MAX_EMPTY_RUN and out["stored"] == 2


def test_price_limit_lock_blocks_buy_up_and_sell_down():
    """A day at one price (High == Low) above the previous close: no buy; below it: no sale."""
    ld.run(today=MON, history_fn=lambda t: _bars(MON), scan_fn=_scan([_row("X.NS", "BUY", 90)]))
    out = ld.run(today=TUE, history_fn=lambda t: _bars(TUE, o=105, h=105, lo=105, c=105), scan_fn=_scan([]))
    assert out["trades"]["quick"]["lapsed"] == 1 and trade_store.load_by_account(ACCOUNT).empty

    _open_trade()   # stop 95: a lower-limit day at 90 would be a stop, but nobody can sell
    ld.run(today=TUE, history_fn=lambda t: _bars(TUE, o=90, h=90, lo=90, c=90), scan_fn=_scan([]))
    assert trade_store.load_by_account(ACCOUNT)["status"].tolist() == ["OPEN"]
    nxt = dt.date(2026, 12, 9)   # next day it trades again and gaps through the stop: out at the open
    ld.run(today=nxt, history_fn=lambda t: _bars(nxt, o=88, h=92, lo=87, c=91), scan_fn=_scan([]))
    t = trade_store.load_by_account(ACCOUNT).iloc[0]
    assert t["status"] == "CLOSED" and t["exit_price"] == 88.0 and "Gapped below" in t["exit_reason"]


def test_review_labels_closed_book_trades_once():
    """The daily job labels each closed book trade, keeps the call's band and market, and skips it next time."""
    import json

    from analysis.lab import books as B
    from analysis.lab import review as rv
    book = next(b for b in B.BOOKS if b.key == "fade15")
    why = {"score": {"total": 91}, "market": "Nifty below its 200-day average (falling market)"}
    tid = trade_store.open_trade("R.NS", 100.0, 100, 85.0, None, reason="Auto: " + json.dumps(why),
                                 account=book.account, strategy=book.strategy, timestamp="2026-12-07T09:15:00")
    trade_store.close_trade(tid, 110.0, "Score faded to 38/100 (below 40): sold at the close",
                            exit_time="2026-12-08T15:30:00")
    assert ld.review_trades(TUE, lambda t: _bars(TUE)) == {"right": 1}
    rec = trade_store.kv_get(rv.REVIEW_KEY, {}, user_id=ld.KV_USER)[str(tid)]
    assert (rec["label"], rec["band"], rec["market"], rec["book"], rec["ticker"]) == (
        "right", "90+", "falling", "fade15", "R.NS")
    assert ld.review_trades(TUE, lambda t: _bars(TUE)) == {}       # a final label is not redone


def test_history_long_enough_for_12_month_strength(monkeypatch):
    """The 10-year replay scored 3/6/12-month strength; 1y of bars (~248) silently dropped the 12-month term."""
    import data.fetcher
    from lab_app import common
    seen = []
    monkeypatch.setattr(data.fetcher, "fetch_single",
                        lambda t, period="1y", interval="1d": seen.append(period) or _bars(MON, n=300))
    ld._fetch("X.NS")
    common._fetch_one("X.NS")
    assert seen == ["2y", "2y"]


# ── study books (big-winner study): monthly buys, weekly fade, monthly re-pick ──

DEC1, DEC2, DEC3, DEC4 = (dt.date(2026, 12, d) for d in (1, 2, 3, 4))
CUPID = {"roe": 22.0, "sales_yoy": 25.0, "op_yoy": 30.0, "op_margin_chg": 1.0, "financial": False,
         "fy_end": "2026-03-31"}
ENDS = {"C.NS": 180.0, "G.NS": 250.0, "R.NS": 100.0, **{f"Z{i}.NS": 90.0 + i for i in range(10)}, "^NSEI": 120.0}


def _ramp(t, last, n=300):
    """n daily bars rising in a straight line from 100 to ENDS[t] (2 years: enough for the 252-day return)."""
    import numpy as np
    c = np.linspace(100.0, ENDS.get(t, 100.0), n)
    return pd.DataFrame({"Open": c, "High": c * 1.01, "Low": c * 0.99, "Close": c, "Volume": 1e5},
                        index=pd.bdate_range(end=last, periods=n))


def _srow(t, action, total, stage=2):
    r = _row(t, action, total)
    r["price"], r["score"]["stage"] = ENDS[t], stage
    return r


def test_helpers_for_the_study_calendar():
    assert ld.month_start(DEC1) and not ld.month_start(DEC2) and not ld.month_start(dt.date(2026, 11, 30))
    assert ld.week_end(DEC4) and not ld.week_end(DEC3)            # Friday / Thursday
    feats = ld.study_features(list(ENDS)[:-1], lambda t: _ramp(t, DEC1))
    assert feats["G.NS"]["rs_pct"] == 100.0 and feats["C.NS"]["rs_pct"] >= 90 > feats["R.NS"]["rs_pct"]
    assert feats["G.NS"]["ret_252"] >= 100 > feats["C.NS"]["ret_252"]
    assert ld.study_features(["X.NS"], lambda t: _ramp(t, DEC1, n=200))["X.NS"]["ret_252"] is None


def test_study_books_buy_on_the_first_trading_day_and_fade_weekly(monkeypatch):
    import json

    from analysis.lab.fundamentals import FUND_KEY
    monkeypatch.setattr(ld, "nifty500", lambda: set(ENDS) - {"^NSEI"})
    trade_store.kv_set(FUND_KEY, {"rows": {"C.NS": CUPID, "G.NS": {"op_yoy": 30.0, "financial": False,
                                                                     "fy_end": "2026-03-31"}}}, user_id=ld.KV_USER)
    rows = [_srow("C.NS", "BUY", 80), _srow("G.NS", "WATCH", 70, stage=3), _srow("R.NS", "BUY", 88)] + [
        _srow(f"Z{i}.NS", "WATCH", 50) for i in range(10)]
    out = ld.run(today=DEC1, history_fn=lambda t: _ramp(t, DEC1), scan_fn=_scan(rows))
    assert out["study_features"] == 13
    assert {k: out["orders"][k] for k in ("quality", "growth", "rising")} == {"quality": 1, "growth": 1, "rising": 1}
    q = trade_store.kv_get("lab_book_orders:quality", [], user_id=ld.KV_USER)
    assert [o["ticker"] for o in q] == ["C.NS"] and q[0]["qty"] == 1111          # ₹10 lakh / 5 / ₹180
    assert "strength rank among Nifty 500 stocks" in q[0]["why"]["rule"] and q[0]["why"]["study"]["rule"] == \
        "cupid_type_v1"
    assert [o["ticker"] for o in trade_store.kv_get("lab_book_orders:growth", [], user_id=ld.KV_USER)] == ["G.NS"]

    out = ld.run(today=DEC2, history_fn=lambda t: _ramp(t, DEC2), scan_fn=_scan(rows))   # fills; no new buys
    assert "quality" not in out["orders"] and out["trades"]["quality"]["filled"] == 1
    t = _book_trades("quality").iloc[0]
    assert t["status"] == "OPEN" and pd.isna(t["sl"]) and json.loads(t["reason"][6:])["study"]["rs_pct"] >= 90

    faded = [dict(r, score=dict(r["score"], total=30)) if r["ticker"] == "C.NS" else r for r in rows]
    ld.run(today=DEC3, history_fn=lambda t: _ramp(t, DEC3), scan_fn=_scan(faded))      # Thursday: holds
    assert _book_trades("quality")["status"].tolist() == ["OPEN"]
    ld.run(today=DEC4, history_fn=lambda t: _ramp(t, DEC4), scan_fn=_scan(faded))      # Friday: sold
    t = _book_trades("quality").iloc[0]
    assert t["status"] == "CLOSED" and "Score faded to 30" in t["exit_reason"]


def test_monthly_repick_sells_the_dropouts_at_the_next_open(monkeypatch):
    monkeypatch.setattr(ld, "nifty500", lambda: set(ENDS) - {"^NSEI"})
    ENDS2 = dict(ENDS, **{"S.NS": 100.0})
    monkeypatch.setitem(globals(), "ENDS", ENDS2)
    rows = [_srow("R.NS", "BUY", 88)]
    ld.run(today=DEC1, history_fn=lambda t: _ramp(t, DEC1), scan_fn=_scan(rows))
    ld.run(today=DEC2, history_fn=lambda t: _ramp(t, DEC2), scan_fn=_scan(rows))
    assert _book_trades("rising")["ticker"].tolist() == ["R.NS"]
    monkeypatch.setattr(ld, "nifty500", lambda: {"R.NS", "S.NS"})
    monkeypatch.setattr(ld, "month_start", lambda d: d == DEC3)          # the next month's buying day
    new = [_srow("R.NS", "BUY", 60), dict(_row("S.NS", "BUY", 90), price=100.0)]
    out = ld.run(today=DEC3, history_fn=lambda t: _ramp(t, DEC3), scan_fn=_scan(new))
    assert out["orders"]["rising"] == 1
    assert trade_store.kv_get("lab_book_sells:rising", {}, user_id=ld.KV_USER)["sell"] == {
        "R.NS": "no longer among the top 10"}
    ld.run(today=DEC4, history_fn=lambda t: _ramp(t, DEC4), scan_fn=_scan(new))
    df = _book_trades("rising").set_index("ticker")
    assert df.loc["R.NS", "status"] == "CLOSED" and df.loc["R.NS", "exit_reason"].startswith(
        "Monthly re-pick: no longer among the top 10, sold at the open")
    assert df.loc["S.NS", "status"] == "OPEN"



def test_steady_rise_score_ranks_nifty500_members_and_feeds_its_book(monkeypatch):
    import numpy as np
    members = {f"N{i}.NS" for i in range(10)}
    monkeypatch.setattr(ld, "nifty500", lambda: members)
    rows = [dict(_row(f"N{i}.NS", "WATCH", 60), smooth=i / 10) for i in range(10)] + [
        dict(_row("X.NS", "BUY", 99), smooth=0.99), dict(_row("N.NS", "BUY", 99), smooth=None)]
    assert ld.add_score3([dict(r, score=dict(r["score"])) for r in rows], members) == 10
    out = ld.run(today=FRI, history_fn=lambda t: _bars(FRI), scan_fn=_scan(rows))
    assert out["score3"] == 10 and "score3" not in rows[10]["score"]          # X.NS: not a member
    assert [r["score"]["score3"] for r in rows[:10]] == list(np.arange(10.0, 101.0, 10.0))
    q = trade_store.kv_get("lab_book_orders:steady", [], user_id=ld.KV_USER)
    assert out["orders"]["steady"] == 2 and [o["ticker"] for o in q] == ["N9.NS", "N8.NS"]   # 100 and 90
    assert q[0]["why"]["rule"].startswith("steady-rise score 100") and q[0]["why"]["score"]["score3"] == 100.0
    from lab_app import common
    monkeypatch.setattr(common, "today_ist", lambda: FRI)
    assert common.saved_scan()["rows"][9]["score"]["score3"] == 100.0           # Top Picks can show it


def test_long_climb_score_ranks_nifty500_members_and_feeds_its_book(monkeypatch):
    members = {f"N{i}.NS" for i in range(10)}
    monkeypatch.setattr(ld, "nifty500", lambda: members)
    rows = [dict(_row(f"N{i}.NS", "WATCH", 60), climb=float(i)) for i in range(10)] + [
        dict(_row("X.NS", "BUY", 99), climb=99.0)]
    out = ld.run(today=FRI, history_fn=lambda t: _bars(FRI), scan_fn=_scan(rows))
    assert out["climb"] == 10 and "climb" not in rows[10]["score"]             # X.NS: not a member
    q = trade_store.kv_get("lab_book_orders:climb", [], user_id=ld.KV_USER)
    assert out["orders"]["climb"] == 2 and [o["ticker"] for o in q] == ["N9.NS", "N8.NS"]   # 100 and 90
    assert q[0]["why"]["score"]["climb"] == 100.0


# ── the main "Lab" account: the 13 Dec face-off winner, plus its winding-down old trades ──

FRI = dt.date(2026, 12, 11)


def test_main_account_buys_weekly_and_old_trades_keep_their_rules(monkeypatch):
    monkeypatch.setattr(ld, "nifty500", lambda: {f"N{i}.NS" for i in range(12)} | {"OLD.NS"})
    old = trade_store.open_trade("OLD.NS", 100.0, 10, 95.0, 110.0, account="Lab", strategy="Lab app auto",
                                 timestamp="2026-12-03T09:15:00")
    rows = [_row(f"N{i}.NS", "BUY", 86 + i / 10) for i in range(12)] + [_row("X.NS", "STRONG BUY", 99),
                                                                       _row("OLD.NS", "BUY", 99)]
    out = ld.run(today=TUE, history_fn=lambda t: _bars(TUE), scan_fn=_scan(rows))   # Tuesday: no main buys
    assert "main" not in out["orders"] and "control" not in out["orders"] and out["orders"]["quick"] == 14
    out = ld.run(today=FRI, history_fn=lambda t: _bars(FRI), scan_fn=_scan(rows))   # week's last trading day
    q = trade_store.kv_get(ld.ORDERS_KEY, [], user_id=ld.KV_USER)
    assert out["orders"]["main"] == 10 and [o["ticker"] for o in q] == [f"N{i}.NS" for i in range(11, 1, -1)]
    assert {o["qty"] for o in q} == {1000}                                 # ₹10 lakh ÷ 10 slots ÷ ₹100
    assert "X.NS" not in {o["ticker"] for o in q}                           # not a Nifty 500 member
    assert trade_store.kv_get(ld.B.CONTROL.orders_key, [], user_id=ld.KV_USER) == []   # no new old-rule buys
    # the old trade in the same account still exits by its old rule (target at ₹110), the new ones by theirs
    nxt = dt.date(2026, 12, 14)
    ld.run(today=nxt, history_fn=lambda t: _bars(nxt, o=100.0, h=111.0, lo=99.0, c=105.0), scan_fn=_scan(rows))
    df = trade_store.load_by_account("Lab").set_index("id")
    assert df.loc[old, "status"] == "CLOSED" and df.loc[old, "exit_reason"] == "Target hit at ₹110.00"
    main = df[df["strategy"] == ld.STRATEGY]
    assert len(main) == 10 and set(main["status"]) == {"OPEN"} and set(main["sl"]) == {85.0}


def test_blend_score_adds_main_score_and_52_week_part():
    rows = [dict(_row("A.NS", "BUY", 90), score=dict(_row("A.NS", "BUY", 90)["score"], parts={"high_tight": 15.0})),
            dict(_row("B.NS", "BUY", 90), score=dict(_row("B.NS", "BUY", 90)["score"], parts={"high_tight": 9.0})),
            dict(_row("C.NS", "BUY", 90), score=dict(_row("C.NS", "BUY", 90)["score"], parts={}))]
    assert ld.add_blend(rows, {"A.NS": 77.5, "C.NS": 80.0}) == 1
    assert rows[0]["score"]["blend"] == 92.5
    assert "blend" not in rows[1]["score"] and "blend" not in rows[2]["score"]


def test_main_scores_reads_todays_main_snapshot_only(monkeypatch):
    from lab_app import common
    snap = {"generated_at": "2026-12-18T10:05:00+00:00", "data": {"A.NS": {"score": 77.5}, "B.NS": {"x": 1}}}
    monkeypatch.setattr(common, "main_kv", lambda key, user: snap if key == "all_scored_snapshot" else None)
    assert common.main_scores(dt.date(2026, 12, 18)) == {"A.NS": 77.5}
    assert common.main_scores(dt.date(2026, 12, 19)) == {}     # yesterday's scan: no blend today
    monkeypatch.setattr(common, "main_kv", lambda key, user: None)
    assert common.main_scores(dt.date(2026, 12, 18)) == {}


def test_grade_all_runs_until_nothing_left():
    import types
    from scripts.lab_daily import grade_all
    left = [200, 200, 37, 0]   # 437 due calls: three passes, not one
    seen = []

    def fake(attempted):
        seen.append(len(attempted))
        n = left.pop(0)
        attempted.update(range(len(attempted), len(attempted) + n))
        return {"scanned": n, "updated": n, "tickers_fetched": 5}
    out = grade_all(types.SimpleNamespace(backfill_returns=fake))
    assert out == {"passes": 3, "scanned": 437, "updated": 437}
    assert seen == [0, 200, 400, 437]   # each pass skips rows already tried; the 4th finds none
