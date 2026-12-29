"""tests/test_audit_dec29_main_fixes.py — Main bugs 13, 16, 17, 20, 21, 22 and 23 of the 29 Dec 2026 check-up."""
from __future__ import annotations

import datetime as dt
import os
import threading
import time
import types

import pandas as pd
import pytest

import trade_store
from trading import watchlist_at_open as wao
from utils import kv

_PAGES = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "dashboard", "pages")
FRI, MON = dt.date(2026, 11, 27), dt.date(2026, 11, 30)
ACCT = "My Account"


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(trade_store, "_SQLITE_PATH", str(tmp_path / "t.db"))
    monkeypatch.setattr(trade_store, "_database_url", lambda: None)
    trade_store.ensure_schema()
    return trade_store


# ── 21: Muharram 2027 (NSE circular CMTR78111) ───────────────────────────────
def test_muharram_2027_is_wednesday_16_june():
    from utils.nse_holidays import is_trading_day
    assert is_trading_day(dt.date(2027, 6, 15)) and not is_trading_day(dt.date(2027, 6, 16))


# ── 20: an order placed while the morning job runs ───────────────────────────
def test_an_order_placed_while_the_morning_job_runs_is_kept(store):
    wao.queue_order("AAA.NS", 100, 95, 110, 10, ACCT, logged_date=FRI)
    bars = pd.DataFrame({"Open": [101.0], "High": [103.0], "Low": [100.0], "Close": [102.0]},
                        index=pd.to_datetime(["2026-11-30"]))

    def slow(t):
        if t == "AAA.NS":
            wao.queue_order("NEW.NS", 100, 95, 110, 10, ACCT, logged_date=MON)
        return bars
    assert wao.process_orders(today=MON, history_fn=slow)["filled"] == 1
    assert [o["ticker"] for o in wao.pending_orders()] == ["NEW.NS"]


def test_two_writers_never_lose_each_others_change(store):
    def add(i):
        kv.update("k", lambda now: (time.sleep(0.01), [*(now or []), i])[1])
    ts = [threading.Thread(target=add, args=(i,)) for i in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert sorted(store.kv_get("k")) == list(range(8))


def test_a_failed_change_is_reported_and_saves_nothing(store):
    store.kv_set("k", [1])
    with pytest.raises(ZeroDivisionError):
        kv.update("k", lambda now: 1 / 0)
    assert store.kv_get("k") == [1] and kv.update("k", lambda now: [*now, 2]) == [1, 2]


def test_holdings_save_while_the_live_app_still_runs_an_older_trade_store(store, monkeypatch):
    """After a deploy the running app keeps its old trade_store, which has no kv_get_strict."""
    from utils import portfolios as pf
    monkeypatch.delattr(store, "kv_get_strict")
    monkeypatch.setattr(store, "kv_get", lambda *a, **k: None)
    row = {"ticker": "AAA.NS", "quantity": 1, "avg_buy_price": 10.0, "date_bought": ""}
    assert pf.save("Papa", [row]) and pf.load(strict=True)["Papa"] == [row]


# ── 17: a stop raised during the day ─────────────────────────────────────────
@pytest.mark.parametrize("changed,closes", [("2026-11-17T12:00:00+05:30", []),
                                            ("2026-11-16T12:00:00+05:30", [(1, 105.0)])])
def test_a_stop_raised_today_ignores_this_mornings_low(monkeypatch, changed, closes):
    import alerts.check_alerts as ca
    import utils.live_price as lp
    from trading import split_adjust
    closed = []
    rows = pd.DataFrame([{"id": 1, "ticker": "AAA.NS", "action": "BUY", "price": 100.0, "quantity": 10, "tp": None,
                          "sl": 105.0, "account": ACCT, "timestamp": "2026-11-10T10:00"}])
    monkeypatch.setattr(ca, "_is_market_hours", lambda: True)
    monkeypatch.setattr(ca, "dispatch", lambda msg, **k: True)
    monkeypatch.setattr(split_adjust, "splits_for", lambda t, thorough=False: ({}, True))
    monkeypatch.setattr(trade_store, "fetch_open", lambda *a, **k: rows)
    monkeypatch.setattr(trade_store, "kv_get", lambda key, default=None, **k: (
        changed if key == trade_store.levels_key(1) else default))
    monkeypatch.setattr(trade_store, "kv_set", lambda *a, **k: True)
    monkeypatch.setattr(trade_store, "close_trade", lambda tid, px, reason="": closed.append((tid, px)) or True)
    monkeypatch.setattr(lp, "get_live_prices_batch",
                        lambda syms, **k: {"AAA.NS": {"price": 109.0, "high": 110.0, "low": 102.0}})
    ca.check_paper_targets({}, "2026-11-17")
    assert closed == closes


# ── 13: a stock that crashed in the last three days ──────────────────────────
def _crashed(drop):
    from analysis.score import CompositeScore
    import dataclasses
    need = {f.name: 0.0 for f in dataclasses.fields(CompositeScore)
            if f.default is dataclasses.MISSING and f.default_factory is dataclasses.MISSING}
    cs = CompositeScore(**need)
    return dataclasses.replace(cs, ticker="AAA.NS", price=100.0, score=82.0, action="STRONG BUY",
                               worst_drop_3d=drop)


@pytest.mark.parametrize("drop,action,verdict", [(-15.0, "WATCHLIST", "WATCH"), (-3.0, "STRONG BUY", None),
                                                 (None, "STRONG BUY", None)])
def test_a_crashed_stock_is_not_called_a_buy(monkeypatch, drop, action, verdict):
    from analysis import high_bar
    from analysis.final_verdict import combine
    from dashboard.shared import cache
    cache.get_composite_score.clear()
    import analysis.score as sc
    monkeypatch.setattr(sc, "score_stock", lambda *a, **k: _crashed(drop))
    monkeypatch.setattr(cache, "get_vix_info", lambda: {})
    monkeypatch.setattr(cache, "_sector_ranking", lambda: None)
    cs = cache.get_composite_score("AAA.NS")
    cache.get_composite_score.clear()
    assert (cs.action, cs.score) == (action, 82.0)
    fv = high_bar.hold_after_crash(combine(composite_score=82, composite_action="STRONG BUY"), drop)
    if verdict:
        assert fv.verdict == verdict and "one day" in fv.primary_reason
    else:
        assert fv.verdict in ("STRONG BUY", "BUY")


# ── 16: the form shows the stop that is saved ────────────────────────────────
def test_the_practice_trade_form_shows_the_stop_it_saves(store, monkeypatch):
    from streamlit.testing.v1 import AppTest
    import dashboard.shared.trade_utils as tu
    monkeypatch.setattr(tu, "_live_quote_price", lambda t: 100.0)
    at = AppTest.from_file(os.path.join(_PAGES, "07_paper_trades.py"), default_timeout=240)
    at.session_state["_pin_unlocked_at_my_portfolio"] = time.time()
    at.run()
    assert not at.exception, at.exception
    src = open(os.path.join(_PAGES, "07_paper_trades.py"), encoding="utf-8").read()
    assert "15% below entry" not in src and "Default = 15% below" not in src
    assert "cap_buy_stop(_form_price, _form_sl)" in src


def test_the_pop_up_shows_the_stop_it_saves(store, monkeypatch):
    from streamlit.testing.v1 import AppTest
    from dashboard.shared import trade_utils as tu
    monkeypatch.setattr(tu, "_live_quote_price", lambda t: 100.0)
    from trading import limit_orders as lo   # a buy happens at once only while the market is open
    monkeypatch.setattr(lo, "market_open", lambda now: True)
    monkeypatch.setattr(lo, "_live_quote", lambda t: {"price": 100.0})
    at = AppTest.from_function(_popover, default_timeout=30)
    at.session_state["_pin_unlocked_at_my_portfolio"] = time.time()
    at.run()
    assert not at.exception, at.exception
    text = " ".join(c.value for c in at.caption)
    assert "SL ₹92.00" in text and "₹85.00" not in text
    at.button(key="t_confirm").click().run()
    assert float(trade_store.fetch_open().iloc[0]["sl"]) == 92.0


def _popover():
    from dashboard.shared import trade_utils as tu
    tu._paper_trade_popover("AAA.NS", 100.0, 85.0, 130.0, reason="x", key="t")


# ── 22: "Re-scan now" ────────────────────────────────────────────────────────
def test_rescan_runs_a_live_scan_even_with_a_current_list(store, monkeypatch):
    from dashboard.shared import cache
    old = {"generated_at": "x", "data": {"scan_time": "old", "breakout_candidates": []}}
    live = {"scan_time": "new", "n_scored": 800}
    monkeypatch.setattr(cache, "_kv_snapshot", lambda *a: old)
    monkeypatch.setattr(cache, "_tw_snapshot_current", lambda g: True)
    monkeypatch.setattr(cache, "_tomorrow_watchlist", lambda n=15: live)
    assert cache.get_tomorrow_watchlist()["scan_time"] == "old"
    assert cache.get_tomorrow_watchlist(force_live=True)["scan_time"] == "new"
    live["n_scored"] = 0                              # prices were down: keep the good list
    assert cache.get_tomorrow_watchlist(force_live=True)["scan_time"] == "old"


def test_the_rescan_button_asks_for_a_live_scan(store, monkeypatch):
    from streamlit.testing.v1 import AppTest
    from dashboard.shared import cache
    asked = []

    def fake(n=15, force_live=False):
        asked.append(force_live)
        return {"scan_time": "27 Nov 15:50", "breakout_candidates": [], "breakdown_watch": [], "reversal_watch": []}
    monkeypatch.setattr(cache, "get_tomorrow_watchlist", fake)
    monkeypatch.setattr(cache, "_tomorrow_watchlist", types.SimpleNamespace(clear=lambda: None))
    at = AppTest.from_file(os.path.join(_PAGES, "04_tomorrow_watchlist.py"), default_timeout=240).run()
    assert not at.exception and asked and not any(asked)
    asked.clear()
    at.button(key="tw_manual_rescan").click().run()
    assert not at.exception and asked[-1] is True          # and the page keeps showing that scan


# ── 23: choosing a mover in Markets ──────────────────────────────────────────
def _movers():
    import pandas as pd
    import streamlit as st
    from dashboard.views import market_live as ml
    n = st.session_state["n"] = st.session_state.get("n", 0) + 1
    df = pd.DataFrame({"ticker": ["AAA.NS", "BBB.NS", "CCC.NS"], "chg_pct": [3.0 + n, 2.0, 1.0]})
    top = df.head(2) if n < 4 else df.tail(2)          # AAA later leaves the top movers
    st.write(f"picked={ml.mover_picker(top, df)}")
    st.button("again", key="again")


def test_a_chosen_mover_survives_a_price_change():
    from streamlit.testing.v1 import AppTest
    at = AppTest.from_function(_movers).run()
    assert "picked=None" in at.markdown[0].value
    at.selectbox(key="ml_drill_sel").select("AAA.NS").run()
    assert "picked=AAA.NS" in at.markdown[0].value
    for _ in range(3):
        at.button(key="again").click().run()
        assert "picked=AAA.NS" in at.markdown[0].value
