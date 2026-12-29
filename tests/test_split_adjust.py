"""A share split or bonus while a paper trade is open changes its quantity and prices, never its result."""
from __future__ import annotations

import datetime as dt
import socket

import pandas as pd
import pytest

import trade_store as store
from trading import split_adjust as SA

EX, TODAY = dt.date(2026, 12, 15), dt.date(2026, 12, 15)


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    def _blocked(*a, **k):
        raise OSError("network blocked")
    monkeypatch.setattr(socket.socket, "connect", _blocked)
    monkeypatch.setattr(socket, "create_connection", _blocked)
    monkeypatch.setattr(store, "_SQLITE_PATH", str(tmp_path / "t.db"))
    monkeypatch.setattr(store, "_database_url", lambda: None)
    store.ensure_schema()


def _trade(price=1000.0, qty=100, sl=850.0, tp=1300.0, ts="2026-12-01T10:00:00"):
    tid = store.open_trade("SPL.NS", price, qty, sl, tp, timestamp=ts)
    return store.fetch_open().set_index("id", drop=False).loc[tid].to_dict()


def _row(tid):
    return store.fetch_open().set_index("id").loc[tid]


def found(ticker, thorough=False):
    return {EX: 2.0}, True


def nothing(ticker, thorough=False):
    return {}, True


def down(ticker, thorough=False):
    return {}, False


@pytest.mark.parametrize("text,factor", [
    ("Bonus 1:1", 2.0), ("BONUS 1:2", 1.5), ("Bonus 3:1", 4.0),
    ("Face Value Split (Sub-Division) - From Rs 10/- Per Share To Rs 2/- Per Share", 5.0),
    ("Face Value Split From Rs 2/- To Re 1/-", 2.0), ("Dividend - Rs 5 Per Share", None), ("Bonus", None),
])
def test_factor_from_nse_wording(text, factor):
    assert SA.factor_from_text(text) == factor


def test_yahoo_event_is_dated_on_the_ex_date():
    doc = {"chart": {"result": [{"events": {"splits": {"1": {"date": 1730087100, "numerator": 2.0, "denominator": 1.0}}}}]}}
    assert SA.parse_yahoo_splits(doc) == {dt.date(2024, 10, 28): 2.0}


def test_split_rescales_the_trade_and_keeps_its_cost():
    t = _trade()
    assert SA.apply_due(store, t, TODAY, found) is True
    r = _row(t["id"])
    assert (r["price"], r["quantity"], r["sl"], r["tp"]) == (500.0, 200, 425.0, 650.0)
    assert SA.apply_due(store, t, TODAY, found) is False            # same split never applied twice
    assert _row(t["id"])["quantity"] == 200


def test_other_source_a_day_apart_is_the_same_split():
    t = _trade()
    SA.apply_due(store, t, TODAY, found)
    late = TODAY + dt.timedelta(days=1)
    assert SA.apply_due(store, t, late, lambda *a, **k: ({late: 2.0}, True)) is False


def test_trade_bought_on_the_ex_date_is_already_in_new_shares():
    t = _trade(ts="2026-12-15T10:00:00")
    assert SA.apply_due(store, t, TODAY, found) is False


def test_split_with_a_future_ex_date_waits():
    t = _trade()
    assert SA.apply_due(store, t, EX - dt.timedelta(days=1), found) is False


def test_best_price_so_far_is_rescaled_too():
    t = _trade()
    store.kv_set(f"paper_peak:{t['id']}", 1100.0)
    SA.apply_due(store, t, TODAY, found)
    assert store.kv_get(f"paper_peak:{t['id']}") == 550.0


def test_block_exit_on_a_split_but_not_on_a_real_fall():
    t = _trade()
    assert SA.blocks_exit(store, t, 505.0, TODAY, found) is True
    assert _row(t["id"])["price"] == 500.0
    u = _trade()
    assert SA.blocks_exit(store, u, 840.0, TODAY, down) is False     # an ordinary stop-out is never held up
    assert SA.blocks_exit(store, u, 505.0, TODAY, nothing) is False  # sources answered: a real crash


def test_unexplained_halving_waits_two_days_then_closes():
    t = _trade()
    assert SA.blocks_exit(store, t, 505.0, TODAY, down) is True
    assert SA.blocks_exit(store, t, 505.0, TODAY + dt.timedelta(days=1), down) is True
    assert SA.blocks_exit(store, t, 505.0, TODAY + dt.timedelta(days=2), down) is False


# ── every place that closes trades ───────────────────────────────────────────

@pytest.fixture
def split_found(monkeypatch):
    monkeypatch.setattr(SA, "splits_for", found)


def _is_open_and_adjusted(tid):
    r = _row(tid)
    return (r["price"], r["quantity"], r["sl"]) == (500.0, 200, 425.0)


def test_alerts_job(split_found, monkeypatch):
    import alerts.check_alerts as ca
    import utils.live_price as lp
    t = _trade()
    sent = []
    monkeypatch.setattr(ca, "_is_market_hours", lambda: True)
    monkeypatch.setattr(lp, "get_live_prices_batch", lambda s, **k: {"SPL.NS": {"price": 505.0, "high": 510.0, "low": 495.0}})
    monkeypatch.setattr(ca, "dispatch", lambda m, **k: sent.append(m) or True)
    assert ca.check_paper_targets({}, TODAY.isoformat()) == 1
    assert _is_open_and_adjusted(t["id"])
    assert "split or bonus" in sent[0] and "hit" not in sent[0]


def test_open_page_auto_close(split_found, monkeypatch):
    import dashboard.shared.trade_utils as tu
    t = _trade()
    monkeypatch.setattr(tu, "_is_market_open", lambda: True)
    monkeypatch.setattr(tu, "_is_squareoff_time", lambda: False)
    monkeypatch.setattr(tu, "_nse_holidays", lambda: set())
    monkeypatch.setattr(tu, "_ist_now", lambda: dt.datetime(2026, 12, 15, 11))
    monkeypatch.setattr(tu, "_portfolio_live_prices", lambda s: {"SPL.NS": {"price": 505.0}})
    assert tu._auto_close_breached() == [] and _is_open_and_adjusted(t["id"])


def _bars(last, o, h, lo, c):
    df = pd.DataFrame({"Open": 500.0, "High": 505.0, "Low": 495.0, "Close": 500.0, "Volume": 1e5},
                      index=pd.bdate_range(end=last, periods=15))
    df.iloc[-1] = [o, h, lo, c, 1e5]
    return df


def test_daily_bar_catch_up(split_found, monkeypatch):
    import dashboard.shared.trade_utils as tu
    t = _trade()
    monkeypatch.setattr(tu, "_ist_now", lambda: dt.datetime(2026, 12, 15, 18))
    assert tu.reconcile_paper_exits(history_fn=lambda tk: _bars(TODAY, 500, 505, 495, 502)) == []
    assert _is_open_and_adjusted(t["id"])


def test_lab_job(split_found):
    from scripts import lab_daily as ld
    book = next(b for b in ld.B.BOOKS if b.key == "main") if any(b.key == "main" for b in ld.B.BOOKS) else ld.B.MAIN
    tid = store.open_trade("SPL.NS", 1000.0, 100, 850.0, None, account=book.account, strategy=book.strategy,
                           timestamp="2026-12-01T09:15:00")
    out = ld.fill_and_manage(TODAY, {}, lambda tk: _bars(TODAY, 500, 505, 495, 502), [book])
    assert out[book.key]["closed"] == 0 and _is_open_and_adjusted(tid)


def test_sweep_adjusts_a_small_bonus_that_hits_no_stop():
    t = _trade()
    done = SA.sweep(store, [t], TODAY, lambda *a, **k: ({EX: 1.1}, True))
    assert done == ["SPL.NS"] and _row(t["id"])["quantity"] == 110


def test_sweep_gives_up_when_the_source_is_down():
    calls = []

    def lookup(tk, thorough=False):
        calls.append(tk)
        return {}, False
    trades = [dict(_trade(), ticker=f"T{i}.NS") for i in range(10)]
    assert SA.sweep(store, trades, TODAY, lookup) == [] and len(calls) == 3
