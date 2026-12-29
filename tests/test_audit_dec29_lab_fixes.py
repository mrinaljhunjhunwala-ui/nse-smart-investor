"""tests/test_audit_dec29_lab_fixes.py — Lab bugs 9, 10, 14, 15, 18, 19, 20 and 24 of the 29 Dec 2026 check-up."""
from __future__ import annotations

import datetime as dt
import os
import socket

import pandas as pd
import pytest

import trade_store
from scripts import lab_daily as ld

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FRI, MON, TUE, WED = dt.date(2026, 12, 4), dt.date(2026, 12, 7), dt.date(2026, 12, 8), dt.date(2026, 12, 9)
QUICK = next(b for b in ld.B.BOOKS if b.key == "quick")
FLAT = (100.0, 101.0, 99.0, 100.0)


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    def _blocked(*a, **k):
        raise OSError("network blocked")
    monkeypatch.setattr(socket.socket, "connect", _blocked)
    monkeypatch.setattr(socket, "create_connection", _blocked)
    monkeypatch.setattr(trade_store, "_SQLITE_PATH", str(tmp_path / "trades.db"))
    monkeypatch.setattr(trade_store, "_database_url", lambda: None)
    monkeypatch.delenv("LAB_MODE", raising=False)
    from trading import split_adjust
    monkeypatch.setattr(split_adjust, "splits_for", lambda t, thorough=False: ({}, True))
    import streamlit as st
    st.cache_data.clear()
    from lab_app import common
    common.enable_lab_storage()


def _bars(by_day: dict):
    """Flat ₹100 sessions, except the days given as (open, high, low, close)."""
    idx = pd.bdate_range(end=max(by_day), periods=30)
    df = pd.DataFrame([by_day.get(d.date(), FLAT) for d in idx], index=idx, columns=["Open", "High", "Low", "Close"])
    return df.assign(Volume=1e5)


def _open(book=QUICK, at="2026-12-04T09:15:00", sl=95.0, tp=110.0, ticker="Y.NS"):
    return trade_store.open_trade(ticker, 100.0, 10, sl, tp, account=book.account, strategy=book.strategy, timestamp=at)


def _run(day, by_day, books=(QUICK,)):
    bars = _bars({day: FLAT, **by_day})
    return ld.fill_and_manage(day, {}, lambda t: bars[bars.index.date <= day], books)


def _trade(tid, account=QUICK.account):
    df = trade_store.load_by_account(account)
    return df[df["id"] == tid].iloc[0]


# ── 10: a stop hit on a day the evening job did not run ──────────────────────
def test_a_stop_hit_on_a_missed_day_closes_the_trade_on_that_day():
    tid = _open()
    _run(MON, {})
    _run(WED, {TUE: (99.0, 100.0, 94.0, 98.0)})      # Tuesday's job never ran
    t = _trade(tid)
    assert (t["status"], float(t["exit_price"]), str(t["exit_time"])[:10]) == ("CLOSED", 95.0, "2026-12-08")


def test_a_day_without_prices_is_checked_once_they_arrive():
    tid = _open()
    _run(MON, {})
    bars = _bars({MON: FLAT})                        # Tuesday's prices are late
    ld.fill_and_manage(TUE, {}, lambda t: bars, (QUICK,))
    _run(WED, {TUE: (99.0, 100.0, 94.0, 98.0)})
    assert _trade(tid)["status"] == "CLOSED"


def test_the_first_run_does_not_rewrite_the_past():
    tid = _open(at="2026-12-04T09:15:00")
    _run(TUE, {MON: (99.0, 100.0, 94.0, 98.0)})      # no record yet of what was checked
    assert _trade(tid)["status"] == "OPEN"


def test_a_stop_moved_later_is_not_hit_by_earlier_days():
    tid = _open()
    _run(MON, {})
    trade_store.edit_trade(tid, sl=97.0)
    trade_store.kv_set(trade_store.levels_key(tid), "2026-12-08T18:00:00+05:30")
    _run(WED, {TUE: (99.0, 100.0, 96.0, 98.0)})
    assert _trade(tid)["status"] == "OPEN"


def test_an_order_filled_on_a_missed_day_has_that_day_checked_too():
    _run(FRI, {})
    trade_store.kv_set(QUICK.orders_key, [{"ticker": "Y.NS", "logged_date": FRI.isoformat(), "ref_close": 100.0,
                                           "qty": 10, "sl": 95.0, "tp": 110.0}], user_id=ld.KV_USER)
    _run(TUE, {MON: (100.0, 101.0, 90.0, 99.0)})     # filled Monday, fell through the stop the same day
    t = trade_store.load_by_account(QUICK.account).iloc[0]
    assert (t["status"], str(t["exit_time"])[:10]) == ("CLOSED", "2026-12-07")


# ── 18: a stop typed on a hand-added trade ───────────────────────────────────
def test_the_evening_job_acts_on_a_hand_added_stop():
    tid = _open(ld.B.HAND, at="2026-12-04T11:00:00", tp=0.0)
    bars = _bars({MON: (99.0, 100.0, 94.0, 98.0)})
    ld.run(today=MON, history_fn=lambda t: bars, scan_fn=lambda: {"rows": [], "error": None})
    t = _trade(tid, "Lab")
    assert (t["status"], float(t["exit_price"])) == ("CLOSED", 95.0)


def test_a_low_from_before_the_buy_does_not_stop_a_hand_trade():
    tid = _open(ld.B.HAND, at="2026-12-07T14:00:00", tp=0.0)
    _run(MON, {MON: (96.0, 101.0, 90.0, 100.0)}, (ld.B.HAND,))
    assert _trade(tid, "Lab")["status"] == "OPEN"
    _run(TUE, {MON: (96.0, 101.0, 90.0, 100.0)}, (ld.B.HAND,))
    assert _trade(tid, "Lab")["status"] == "OPEN"


def test_the_page_says_the_lab_sells_a_hand_trade_at_its_stop():
    from lab_app import ui
    assert "stop" in ui.sell_rule(None) and "does not sell" not in ui.sell_rule(None)


# ── 19: an order placed before the market opens ──────────────────────────────
_ROW = {"ticker": "AAA.NS", "price": 200.0, "buckets": [],
        "score": {"total": 88, "action": "BUY", "stage": 2, "reasons": ["x"], "parts": {}}}


@pytest.mark.parametrize("clock,fills", [((8, 30), MON), ((18, 0), TUE)])
def test_an_early_morning_order_buys_that_morning(monkeypatch, clock, fills):
    from analysis import verdict_ledger as vl
    from lab_app import common, trade
    from trading.watchlist_at_open import fill_day_of
    monkeypatch.setattr(vl, "_now_ist", lambda: dt.datetime(2026, 12, 7, *clock, tzinfo=common.IST))
    monkeypatch.setattr(common, "lab_scan", lambda: {"rows": []})
    trade.place(_ROW, 5, 200.0, now_open=False)
    (o,) = trade_store.kv_get(ld.B.MINE.orders_key, [], user_id=ld.KV_USER)
    assert fill_day_of(o["logged_date"]) == fills


# ── 20: an order placed while the job is filling others ──────────────────────
def test_a_pick_ordered_while_the_job_runs_is_kept(monkeypatch):
    from lab_app import common, trade
    book = ld.B.MINE
    monkeypatch.setattr(common, "lab_scan", lambda: {"rows": []})
    trade.place(dict(_ROW, ticker="OLD.NS"), 5, 100.0, now_open=False, today=FRI)
    bars = _bars({MON: FLAT})

    def slow_history(t):
        if trade_store.fetch_open("Lab").empty:
            trade.place(dict(_ROW, ticker="NEW.NS"), 5, 100.0, now_open=False, today=MON)
        return bars
    ld.fill_and_manage(MON, {}, slow_history, (book,))
    assert {o["ticker"] for o in trade_store.kv_get(book.orders_key, [], user_id=ld.KV_USER)} == {"NEW.NS"}


# ── 15: a trade bought after the last scan ───────────────────────────────────
def test_a_trade_newer_than_the_prices_shows_no_profit():
    from analysis.lab import book_stats as bs
    df = pd.DataFrame([{"ticker": "Y.NS", "price": 100.0, "quantity": 10, "status": "OPEN", "exit_price": None,
                        "timestamp": "2026-12-08T10:00:00", "exit_time": None}])
    old, new = bs.results(df, {"Y.NS": 80.0}, "2026-12-07"), bs.results(df, {"Y.NS": 80.0}, "2026-12-08")
    assert old["gross"].iloc[0] == 0 and new["gross"].iloc[0] == -200
    s = bs.summary("main", df, {"Y.NS": 80.0}, {}, TUE, as_of="2026-12-07")
    assert s["equity"] > ld.B.CAPITAL - 100


def _page(name):
    from streamlit.testing.v1 import AppTest
    at = AppTest.from_file(os.path.join(_ROOT, "lab_app", "pages", name), default_timeout=120).run()
    assert not at.exception, at.exception
    return at


def _save_scan(day: dt.date):
    from lab_app import common
    common.save_scan({"rows": [_ROW], "market_falling": False}, day)


def test_today_page_shows_no_profit_for_a_trade_newer_than_the_scan():
    from lab_app import common
    today = common.today_ist()
    _save_scan(today - dt.timedelta(days=1))
    trade_store.open_trade("AAA.NS", 400.0, 10, 340.0, None, account="Lab", strategy=ld.B.MINE.strategy,
                           timestamp=f"{today}T10:00:00")
    text = " ".join(m.value for m in _page("home.py").markdown)
    assert "₹400.00</td><td class=\"r\">—</td>" in text and "-51.1%" not in text


# ── 14: opening Top Picks in market hours ────────────────────────────────────
@pytest.mark.parametrize("clock,as_of,saved", [
    ((11, 0), MON, 0),      # market open: Monday's prices must not become Tuesday's calls
    ((15, 45), MON, 0),     # closed, but the evening scan has not run yet
    ((18, 0), TUE, 1),
])
def test_top_picks_only_records_calls_on_final_prices(monkeypatch, clock, as_of, saved):
    from analysis import verdict_ledger as vl
    from lab_app import common
    monkeypatch.setattr(vl, "_now_ist", lambda: dt.datetime(2026, 12, 8, *clock, tzinfo=common.IST))
    monkeypatch.setattr(common, "today_ist", lambda: TUE)
    calls = []
    monkeypatch.setattr(common, "log_lab_calls", lambda picks: calls.append(len(picks)))
    _save_scan(as_of)
    _page("top_picks.py")
    assert len(calls) == saved


# ── 9: enough history for 5-day results ──────────────────────────────────────
def test_watchlist_reads_enough_days_for_five_day_results(monkeypatch):
    from dashboard.shared import cache
    asked = []
    monkeypatch.setattr(cache, "get_tw_ledger", lambda limit=0, source=None: asked.append(limit))
    from lab_app import common
    _save_scan(common.today_ist())
    _page("watchlist.py")
    assert asked and min(asked) >= 20 * 400          # about 385 names are saved each evening


# ── 24: how many stocks were scanned ─────────────────────────────────────────
def test_pages_say_the_real_number_of_stocks_scanned():
    from analysis.lab import books
    from lab_app import common
    assert "828 NSE stocks" in common.scan_line({"as_of": "2026-12-08", "rows": [{}] * 828})
    assert not [b.name for b in books.BOOKS if "1,050" in b.about]
    text = open(os.path.join(_ROOT, "lab_app", "pages", "experiments.py"), encoding="utf-8").read()
    assert "1,050" not in text
