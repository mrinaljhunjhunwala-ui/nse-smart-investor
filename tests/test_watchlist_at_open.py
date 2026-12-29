"""Paper record of Tomorrow's Watchlist picks filled at the next session's open."""
from __future__ import annotations

import time
import datetime as dt

import pandas as pd
import pytest

from trading import watchlist_at_open as wao
from trading.paper_exits import REASON_STOP, find_exit


def _bars(rows):
    """rows: list of (date, open, high, low, close)."""
    return pd.DataFrame(
        {"Open": [r[1] for r in rows], "High": [r[2] for r in rows],
         "Low": [r[3] for r in rows], "Close": [r[4] for r in rows]},
        index=pd.to_datetime([r[0] for r in rows]),
    )


ORDER = {"logged_date": "2026-11-27", "ticker": "AAA.NS", "ref_close": 100.0, "sl": 95.0, "tp": 110.0}
MON = dt.date(2026, 11, 30)


# ── pure fill rule ──────────────────────────────────────────────────────────

def test_fills_at_next_sessions_open_skipping_the_weekend():
    bars = _bars([("2026-11-27", 99, 101, 98, 100), ("2026-11-30", 102, 104, 101, 103)])
    r = wao.fill_order(ORDER, bars, today=MON)
    assert r == {"status": "filled", "fill_date": MON, "fill_price": 102.0, "at_open": True,
                 "exit_reason": None}


def test_skips_an_nse_holiday():
    # Tue 24 Nov 2026 was a holiday: Monday's picks fill on Wednesday's open
    o = dict(ORDER, logged_date="2026-11-23")
    r = wao.fill_order(o, _bars([("2026-11-25", 101, 103, 100, 102)]), today=dt.date(2026, 11, 25))
    assert r["fill_date"] == dt.date(2026, 11, 25) and r["fill_price"] == 101.0


def test_gap_through_stop_fills_then_exits_at_the_open():
    r = wao.fill_order(ORDER, _bars([("2026-11-30", 92, 96, 90, 94)]), today=MON)
    assert r["fill_price"] == 92.0 and r["exit_reason"] == wao.REASON_GAP_STOP


def test_gap_past_target_fills_then_exits_at_the_open():
    r = wao.fill_order(ORDER, _bars([("2026-11-30", 112, 113, 108, 109)]), today=MON)
    assert r["fill_price"] == 112.0 and r["exit_reason"] == wao.REASON_GAP_TARGET


def test_waits_for_the_open_then_lapses_when_the_stock_did_not_trade():
    assert wao.fill_order(ORDER, _bars([("2026-11-27", 99, 101, 98, 100)]), today=MON) == {"status": "pending"}
    assert wao.fill_order(ORDER, None, today=MON) == {"status": "pending"}
    skipped_day = _bars([("2026-12-01", 101, 102, 100, 101)])
    assert wao.fill_order(ORDER, skipped_day, today=dt.date(2026, 12, 1))["status"] == "lapsed"
    assert wao.fill_order(ORDER, None, today=dt.date(2026, 12, 15))["status"] == "lapsed"


def test_exit_replay_counts_the_fill_day_for_an_open_fill_only():
    bars = _bars([("2026-11-30", 100, 101, 94, 96)])     # fill day dips through the 95 stop
    hit = find_exit(bars, "2026-11-30T09:15:00", sl=95, tp=110)
    assert hit == {"exit_price": 95.0, "exit_date": MON, "reason": REASON_STOP}
    assert find_exit(bars, "2026-11-30T10:15:00", sl=95, tp=110) is None   # mid-day entry: unchanged
    assert find_exit(bars, "2026-11-30", sl=95, tp=110) is None            # date-only stamp: unchanged


# ── store round trip ────────────────────────────────────────────────────────

@pytest.fixture
def store(tmp_path, monkeypatch):
    import trade_store
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(trade_store, "_SQLITE_PATH", str(tmp_path / "wao.db"))
    trade_store.ensure_schema()
    return trade_store


ACCT = "My Account"


def test_queue_fill_and_close_round_trip(store, monkeypatch):
    from dashboard.shared import trade_utils as tu

    fri = dt.date(2026, 11, 27)
    assert wao.queue_order("AAA.NS", 100, 95, 110, 10, ACCT, "Tomorrow Watch", logged_date=fri) == MON
    wao.queue_order("GAP.NS", 200, 190, 220, 5, ACCT, logged_date=fri)
    wao.queue_order("GAP.NS", 200, 190, 220, 7, ACCT, logged_date=fri)        # re-placed: replaces
    with pytest.raises(ValueError):
        wao.queue_order("BAD.NS", 100, 105, 110, 1, ACCT, logged_date=fri)    # stop above the close
    # An order auto-queued by the first version (no account) is dropped, never filled
    store.kv_set(wao.ORDERS_KEY, store.kv_get(wao.ORDERS_KEY, [], user_id=wao.KV_USER)
                 + [{"logged_date": "2026-11-27", "ticker": "AUTO.NS", "ref_close": 50, "sl": 45, "tp": 60}],
                 user_id=wao.KV_USER)
    assert [o["ticker"] for o in wao.pending_orders(ACCT)] == ["AAA.NS", "GAP.NS"]

    frames = {
        "AAA.NS": _bars([("2026-11-30", 100, 103, 94, 96)]),          # opens 100 (under the 100.50 limit), dips to the stop
        "GAP.NS": _bars([("2026-11-30", 185, 188, 180, 186)]),        # opens below its 190 stop
        "AUTO.NS": _bars([("2026-11-30", 51, 52, 50, 51)]),
    }
    counts = wao.process_orders(today=MON, history_fn=frames.get)
    assert counts["filled"] == 2 and counts["gapped"] == 1
    assert store.kv_get(wao.ORDERS_KEY, [], user_id=wao.KV_USER) == []

    df = store.load_by_account(ACCT).set_index("ticker")
    assert "AUTO.NS" not in df.index
    assert df.loc["AAA.NS", "price"] == 100.0 and df.loc["AAA.NS", "timestamp"] == "2026-11-30T09:15:00"
    assert df.loc["AAA.NS", "quantity"] == 10 and df.loc["AAA.NS", "status"] == "OPEN"
    gap = df.loc["GAP.NS"]
    assert gap["quantity"] == 7 and gap["status"] == "CLOSED" and gap["exit_price"] == 185.0 and gap["pnl"] == 0

    monkeypatch.setattr(tu, "paper_account_type", lambda name: "CNC")
    closed = tu.reconcile_paper_exits(account=ACCT, history_fn=frames.get)
    assert [c["ticker"] for c in closed] == ["AAA"]                    # stop hit on the fill day
    assert store.load_by_account(ACCT).set_index("ticker").loc["AAA.NS", "exit_price"] == 95.0

    # Gap vs the close the ledger logged; a manual trade in the same account is not counted
    store.open_trade("MAN.NS", 100.0, 1, 95.0, 110.0, account=ACCT)
    ledger = pd.DataFrame({"logged_date": ["2026-11-27", "2026-11-27"], "ticker": ["AAA.NS", "GAP.NS"],
                           "entry_price": [100.0, 200.0]})
    tab = wao.gap_table(store.load_by_account(ACCT), ledger).set_index("ticker")
    assert list(tab.index) == ["AAA.NS", "GAP.NS"]
    assert tab.loc["AAA.NS", "gap_pct"] == pytest.approx(0.0)          # opened at the logged close
    assert tab.loc["GAP.NS", "ret_open"] == pytest.approx(0.0)
    assert tab.loc["GAP.NS", "ret_close"] == pytest.approx(-7.5)       # what the close-based view hides
    st = wao.gap_stats(tab.reset_index())
    assert st["n_filled"] == 2 and st["gapped_out"] == 1 and st["worse"] == 0


def test_a_rerun_after_a_crash_does_not_fill_twice(store, monkeypatch):
    wao.queue_order("AAA.NS", 100, 95, 110, 10, ACCT, logged_date=dt.date(2026, 11, 27))
    frames = {"AAA.NS": _bars([("2026-11-30", 101, 103, 100, 102)])}

    def fails(*a, **k):
        raise OSError("database gone")
    monkeypatch.setattr(wao.kv, "update", fails)        # order list save fails
    wao.process_orders(today=MON, history_fn=frames.get)
    wao.process_orders(today=MON, history_fn=frames.get)
    assert (store.load_by_account(ACCT)["ticker"] == "AAA.NS").sum() == 1


def _popover_app(next_open):
    from dashboard.shared import trade_utils as tu
    tu._paper_trade_popover("AAA.NS", 100.0, 95.0, 110.0, reason="Tomorrow Watch", key="t",
                            next_open=next_open)


def test_watchlist_button_places_an_order_for_the_open_when_closed(store, monkeypatch):
    from streamlit.testing.v1 import AppTest
    from dashboard.shared import trade_utils as tu
    monkeypatch.setattr(tu, "_is_market_open", lambda: False)
    monkeypatch.setattr(tu, "_live_quote_price", lambda tk: 105.0)
    monkeypatch.setattr(tu, "paper_list_accounts", lambda: ["My Account"])
    monkeypatch.setattr(tu, "paper_account_type", lambda name: "CNC")
    at = AppTest.from_function(_popover_app, kwargs={"next_open": True})
    at.session_state["_pin_unlocked_at_my_portfolio"] = time.time()
    at.run()
    assert not at.exception
    assert at.number_input(key="t_limit_open").value == 100.5     # close + 0.5%
    at.number_input(key="t_limit_open").set_value(99.0).run()
    at.button(key="t_confirm_open").click().run()
    assert [(o["ticker"], o["limit"]) for o in wao.pending_orders("My Account")] == [("AAA.NS", 99.0)]
    assert store.load_by_account("My Account").empty                   # nothing filled at the close
    # Other pages (no next_open) still fill straight away at the live price
    at2 = AppTest.from_function(_popover_app, kwargs={"next_open": False})
    at2.session_state["_pin_unlocked_at_my_portfolio"] = time.time()
    at2.run()
    assert not at2.exception and at2.button(key="t_confirm") is not None


def test_opened_label_says_when_and_how():
    from dashboard.shared.trade_utils import opened_label
    tue = dt.date(2026, 12, 1)
    assert opened_label("2026-12-01T09:15:00", wao.STRATEGY, today=tue) == (
        "Opened Tue 01 Dec 2026, 09:15 (today) · "
        "bought at the 09:15 open (watchlist order placed after the close)")
    assert opened_label("2026-11-18T01:51:31.2", "Manual", today=tue) == (
        "Opened Wed 18 Nov 2026, 01:51 (13 days ago) · opened by you")
    assert opened_label(None, today=tue) == ""
    assert opened_label("2026-12-01T12:00:00", wao.STRATEGY, today=tue).startswith(
        "Opened Tue 01 Dec 2026 during the session (today) · bought at your limit price")


# ── limit price (Dec 2026: default = logged close + 0.5%) ──────────────────

PHX = {"logged_date": "2026-11-30", "ticker": "PHOENIXLTD.NS", "ref_close": 2331.60,
       "sl": 2167.12, "tp": 2716.55, "limit": 2343.26}
TUE = dt.date(2026, 12, 1)


def test_gap_up_above_the_limit_fills_at_the_limit_when_price_comes_back():
    # PHOENIXLTD 1 Dec 2026: opened +10% at 2564.70, fell to 2245
    r = wao.fill_order(PHX, _bars([("2026-12-01", 2564.70, 2564.70, 2245.0, 2260.0)]), today=TUE)
    assert r == {"status": "filled", "fill_date": TUE, "fill_price": 2343.26, "at_open": False,
                 "exit_reason": None, "exit_price": None}


def test_open_at_or_under_the_limit_buys_at_the_open():
    r = wao.fill_order(PHX, _bars([("2026-12-01", 2340.0, 2400.0, 2300.0, 2390.0)]), today=TUE)
    assert r["fill_price"] == 2340.0 and r["at_open"] is True


def test_never_reaching_the_limit_is_not_filled():
    r = wao.fill_order(PHX, _bars([("2026-12-01", 2564.70, 2600.0, 2400.0, 2450.0)]), today=TUE)
    assert r["status"] == "lapsed" and "never came down" in r["why"]


def test_default_and_custom_limits_and_their_checks(store):
    assert wao.default_limit(2331.60) == 2343.26
    wao.queue_order("PHOENIXLTD.NS", 2331.60, 2167.12, 2716.55, 30, ACCT, logged_date=MON)
    assert wao.pending_orders(ACCT)[0]["limit"] == 2343.26
    wao.queue_order("PHOENIXLTD.NS", 2331.60, 2167.12, 2716.55, 30, ACCT, logged_date=MON, limit=2300)
    assert [o["limit"] for o in wao.pending_orders(ACCT)] == [2300.0]
    for bad in (2100.0, 2800.0):                        # below the stop / above the target
        with pytest.raises(ValueError):
            wao.queue_order("PHOENIXLTD.NS", 2331.60, 2167.12, 2716.55, 30, ACCT, logged_date=MON, limit=bad)


def test_limit_fill_and_unfilled_order_round_trip(store):
    wao.queue_order("PHOENIXLTD.NS", 2331.60, 2167.12, 2716.55, 30, ACCT, logged_date=MON)
    wao.queue_order("RUNAWAY.NS", 100, 95, 120, 10, ACCT, logged_date=MON)
    frames = {"PHOENIXLTD.NS": _bars([("2026-12-01", 2564.70, 2564.70, 2245.0, 2260.0)]),
              "RUNAWAY.NS": _bars([("2026-12-01", 104, 108, 103, 107)])}
    c = wao.process_orders(today=TUE, history_fn=frames.get)
    assert c["filled"] == 1 and c["lapsed"] == 1
    row = store.load_by_account(ACCT).iloc[0]
    assert row["price"] == 2343.26 and row["timestamp"] == "2026-12-01T12:00:00" and row["sl"] == 2167.12
    assert [o["ticker"] for o in wao.lapsed_orders()] == ["RUNAWAY.NS"]
    assert "never came down" in wao.lapsed_orders()[0]["why"]


def test_source_split_scores_app_picks_apart_from_manual():
    import pandas as pd
    from trading.watchlist_at_open import STRATEGY, source_split
    t = pd.DataFrame([
        {"ticker": "A.NS", "strategy": STRATEGY, "price": 100, "status": "OPEN", "exit_price": None},
        {"ticker": "B.NS", "strategy": STRATEGY, "price": 100, "status": "CLOSED", "exit_price": 90},
        {"ticker": "C.NS", "strategy": "Manual", "price": 50, "status": "CLOSED", "exit_price": 60},
        {"ticker": "D.NS", "strategy": "Manual", "price": 50, "status": "OPEN", "exit_price": None},
    ])
    s = source_split(t, {"A.NS": 110})          # D has no price: left out of the average
    assert s[wao.LABEL_OLD_RULE] == {"n": 2, "closed": 1, "wins": 0, "avg_pct": 0.0}
    assert s["My picks"] == {"n": 2, "closed": 1, "wins": 1, "avg_pct": 20.0}
    assert source_split(pd.DataFrame(), {}) == {}
