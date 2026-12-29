"""Paper Trades audit (Dec 2026): honest close buttons, no invented levels, net charts,
queued orders vs manual trades, account rename, limit-fill stops, short trades."""
from __future__ import annotations

import time
import datetime as dt
import os
import socket

import pandas as pd
import pytest
from streamlit.testing.v1 import AppTest

from dashboard.shared import trade_utils as tu
from trading import watchlist_at_open as wao
from trading.paper_exits import REASON_STOP, find_exit

_PAGE = os.path.join(os.path.dirname(__file__), "..", "dashboard", "pages", "07_paper_trades.py")
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
ACCT = "My Account"


def _bars(rows):
    return pd.DataFrame(
        {"Open": [r[1] for r in rows], "High": [r[2] for r in rows],
         "Low": [r[3] for r in rows], "Close": [r[4] for r in rows]},
        index=pd.to_datetime([r[0] for r in rows]),
    )


@pytest.fixture
def store(tmp_path, monkeypatch):
    import trade_store
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(trade_store, "_SQLITE_PATH", str(tmp_path / "audit.db"))
    monkeypatch.setattr(socket.socket, "connect", lambda *a, **k: (_ for _ in ()).throw(OSError("blocked")))
    trade_store.ensure_schema()
    return trade_store


def _page(monkeypatch, quotes):
    monkeypatch.setattr(tu, "_portfolio_live_prices", lambda syms: quotes)
    monkeypatch.setattr(tu, "_auto_close_breached", lambda *a, **k: [])
    monkeypatch.setattr(tu, "reconcile_paper_exits", lambda *a, **k: [])
    at = AppTest.from_file(_PAGE, default_timeout=120)
    at.session_state["_pin_unlocked_at_my_portfolio"] = time.time()
    at.run()
    assert not at.exception
    return at


def _btn(at, key):
    return next((b for b in at.button if b.key == key), None)


# ── 1, 2, 3: page buttons and levels ─────────────────────────────────────────

def test_target_and_stop_buttons_need_a_live_price_past_the_level(store, monkeypatch):
    tid = store.open_trade("AAA.NS", 100.0, 10, 95.0, 110.0, account=ACCT)
    at = _page(monkeypatch, {"AAA.NS": {"price": 105.0, "prev": 104.0}})
    assert _btn(at, f"cl_tp_{tid}").disabled and _btn(at, f"cl_sl_{tid}").disabled
    assert not _btn(at, f"cl_live_{tid}").disabled
    at = _page(monkeypatch, {"AAA.NS": {"price": 112.0, "prev": 104.0}})
    assert not _btn(at, f"cl_tp_{tid}").disabled
    # an end-of-day quote is not live: nothing to close at
    at = _page(monkeypatch, {"AAA.NS": {"price": 112.0, "prev": 104.0, "eod": True}})
    assert _btn(at, f"cl_tp_{tid}").disabled


def test_no_live_price_disables_close_and_says_so(store, monkeypatch):
    tid = store.open_trade("AAA.NS", 100.0, 10, 95.0, 110.0, account=ACCT)
    at = _page(monkeypatch, {})
    assert _btn(at, f"cl_live_{tid}").disabled
    text = " ".join(m.value for m in at.markdown)
    assert "Price unavailable" in text and "In Profit" not in text


def test_missing_stop_and_target_are_not_invented(store, monkeypatch):
    tid = store.open_trade("AAA.NS", 100.0, 10, None, None, account=ACCT)
    at = _page(monkeypatch, {"AAA.NS": {"price": 200.0, "prev": 190.0}})
    assert _btn(at, f"cl_tp_{tid}") is None and _btn(at, f"cl_sl_{tid}") is None
    text = " ".join(m.value for m in at.markdown)
    assert "TARGET HIT" not in text and "no stop" in text and "no target" in text
    edits = {n.key: n.value for n in at.number_input}
    assert edits[f"esl_{tid}"] is None and edits[f"etp_{tid}"] is None


def test_edit_refuses_stop_at_or_above_target(store, monkeypatch):
    tid = store.open_trade("AAA.NS", 100.0, 10, 95.0, 110.0, account=ACCT)
    at = _page(monkeypatch, {"AAA.NS": {"price": 105.0, "prev": 104.0}})
    at.number_input(key=f"esl_{tid}").set_value(115.0)
    at.button(key=f"esv_{tid}").click().run()
    assert any("must be below the target" in e.value for e in at.error)
    assert store.load_by_account(ACCT).iloc[0]["sl"] == 95.0


# ── 6: charts use net P&L in close order ─────────────────────────────────────

def test_equity_curve_is_net_and_in_close_order(store, monkeypatch):
    a = store.open_trade("AAA.NS", 100.0, 10, 90.0, 120.0, timestamp="2026-11-01T10:00:00")
    b = store.open_trade("BBB.NS", 100.0, 10, 90.0, 120.0, timestamp="2026-11-05T10:00:00")
    store.close_trade(b, 110.0, "t", exit_time="2026-11-06T15:30:00")   # opened later, closed first
    store.close_trade(a, 95.0, "t", exit_time="2026-11-20T15:30:00")
    at = _page(monkeypatch, {})
    eq = next(c for c in at.get("plotly_chart") if "Equity Curve" in c.proto.spec)
    import json
    fig = json.loads(eq.proto.spec)
    tickers = [d[0] for d in fig["data"][0]["customdata"]]
    assert tickers == ["BBB.NS", "AAA.NS"]
    assert fig["data"][0]["customdata"][0][1] < 100     # gross +100, less est. charges


# ── 4: a manual same-day trade must not eat the queued order ─────────────────

def test_manual_same_day_trade_does_not_swallow_the_queued_order(store):
    wao.queue_order("AAA.NS", 100, 95, 110, 10, ACCT, logged_date=dt.date(2026, 11, 27))
    store.open_trade("AAA.NS", 99.0, 1, 95.0, 110.0, account=ACCT, timestamp="2026-11-30T10:00:00")
    c = wao.process_orders(today=dt.date(2026, 11, 30),
                           history_fn={"AAA.NS": _bars([("2026-11-30", 100, 103, 99, 102)])}.get)
    assert c["filled"] == 1
    df = store.load_by_account(ACCT)
    assert (df["strategy"] == wao.STRATEGY).sum() == 1 and len(df) == 2


# ── 5: rename / delete carry pending orders ──────────────────────────────────

def test_rename_moves_pending_orders_and_delete_drops_them(store):
    wao.queue_order("AAA.NS", 100, 95, 110, 10, "Old", logged_date=dt.date(2026, 11, 27))
    wao.queue_order("BBB.NS", 100, 95, 110, 10, "Other", logged_date=dt.date(2026, 11, 27))
    tu.paper_rename_account("Old", "New")
    assert [o["ticker"] for o in wao.pending_orders("New")] == ["AAA.NS"] and not wao.pending_orders("Old")
    tu.paper_delete_account("New")
    assert not wao.pending_orders("New") and [o["ticker"] for o in wao.pending_orders("Other")] == ["BBB.NS"]


# ── 9, 13: live auto-close fills at the market, both sides ───────────────────

def _auto(monkeypatch, rows, price):
    closed = {}
    monkeypatch.setattr(tu, "_is_market_open", lambda: True)
    monkeypatch.setattr(tu, "_is_squareoff_time", lambda: False)
    monkeypatch.setattr(tu, "_ist_now", lambda: dt.datetime(2026, 11, 17, 9, 20, tzinfo=IST))
    monkeypatch.setattr(tu._store, "fetch_open", lambda account=None: pd.DataFrame(rows))
    monkeypatch.setattr(tu, "_portfolio_live_prices", lambda syms: {"ABC.NS": {"price": price}})
    monkeypatch.setattr(tu, "paper_account_type", lambda a: "CNC")
    monkeypatch.setattr(tu, "paper_close_trade", lambda tid, px, why: closed.update({tid: (px, why)}))
    return tu._auto_close_breached(), closed


def test_target_gap_fills_at_the_market_price(monkeypatch):
    row = {"id": 1, "ticker": "ABC.NS", "price": 100, "quantity": 10, "sl": 95, "tp": 110, "account": ACCT}
    out, closed = _auto(monkeypatch, [row], 118.0)
    assert closed[1][0] == 118.0 and out[0]["pnl"] == 180


def test_short_trade_stop_and_target_are_mirrored(monkeypatch):
    row = {"id": 2, "ticker": "ABC.NS", "price": 100, "quantity": 10, "sl": 105, "tp": 90,
           "account": ACCT, "action": "SELL"}
    out, closed = _auto(monkeypatch, [row], 107.0)                 # price rose past the stop
    assert "stop" in closed[2][1] and out[0]["pnl"] == -70
    out, closed = _auto(monkeypatch, [row], 88.0)                  # fell past the target
    assert "target" in closed[2][1] and out[0]["pnl"] == 120
    out, closed = _auto(monkeypatch, [row], 98.0)                  # in between: stays open
    assert out == [] and closed == {}


def test_eod_quote_does_not_auto_close(monkeypatch):
    row = {"id": 1, "ticker": "ABC.NS", "price": 100, "quantity": 10, "sl": 95, "tp": 110, "account": ACCT}
    monkeypatch.setattr(tu, "_portfolio_live_prices", lambda syms: {"ABC.NS": {"price": 80.0, "eod": True}})
    closed = {}
    monkeypatch.setattr(tu, "_is_market_open", lambda: True)
    monkeypatch.setattr(tu, "_is_squareoff_time", lambda: False)
    monkeypatch.setattr(tu, "_ist_now", lambda: dt.datetime(2026, 11, 17, 9, 20, tzinfo=IST))
    monkeypatch.setattr(tu._store, "fetch_open", lambda account=None: pd.DataFrame([row]))
    monkeypatch.setattr(tu, "paper_account_type", lambda a: "CNC")
    monkeypatch.setattr(tu, "paper_close_trade", lambda tid, px, why: closed.update({tid: px}))
    assert tu._auto_close_breached() == [] and closed == {}


# ── 10: limit fill whose day dipped to the stop ──────────────────────────────

def test_limit_fill_day_low_through_stop_closes_at_stop():
    order = {"logged_date": "2026-11-27", "ticker": "AAA.NS", "ref_close": 100.0, "sl": 95.0,
             "tp": 110.0, "limit": 100.5}
    r = wao.fill_order(order, _bars([("2026-11-30", 104, 105, 94, 96)]), today=dt.date(2026, 11, 30))
    assert r["fill_price"] == 100.5 and r["exit_price"] == 95.0 and r["exit_reason"] == wao.REASON_LIMIT_STOP
    # a trade already open from a 12:00 limit fill is replayed the same way
    hit = find_exit(_bars([("2026-11-30", 104, 105, 94, 96)]), "2026-11-30T12:00:00", sl=95, tp=110)
    assert hit == {"exit_price": 95.0, "exit_date": dt.date(2026, 11, 30), "reason": REASON_STOP}
    # the target is not counted on the fill day (it may have come before the fill)
    assert find_exit(_bars([("2026-11-30", 104, 112, 100, 101)]), "2026-11-30T12:00:00", sl=95, tp=110) is None


def test_limit_fill_stopped_same_day_round_trip(store):
    wao.queue_order("AAA.NS", 100, 95, 110, 10, ACCT, logged_date=dt.date(2026, 11, 27))
    wao.process_orders(today=dt.date(2026, 11, 30),
                       history_fn={"AAA.NS": _bars([("2026-11-30", 104, 105, 94, 96)])}.get)
    row = store.load_by_account(ACCT).iloc[0]
    assert row["status"] == "CLOSED" and row["exit_price"] == 95.0 and row["pnl"] == pytest.approx(-55.0)


# ── 11: catch-up gap exits are stamped at the open ───────────────────────────

def test_catchup_gap_is_stamped_at_the_open(store, monkeypatch):
    store.open_trade("AAA.NS", 100.0, 10, 95.0, 110.0, account=ACCT, timestamp="2026-11-27T10:00:00")
    monkeypatch.setattr(tu, "paper_account_type", lambda name: "CNC")
    tu.reconcile_paper_exits(account=ACCT, history_fn=lambda tk: _bars([("2026-11-30", 90, 92, 88, 91)]))
    assert store.load_by_account(ACCT).iloc[0]["exit_time"] == "2026-11-30T09:15:00"
