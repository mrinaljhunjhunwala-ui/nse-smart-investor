"""tests/test_lab_close_pick.py — the lab's strong-close book: live pick before the close
(scripts/lab_close_pick.py), fill at the close and sale at the next open (scripts/lab_daily.py). Offline."""
from __future__ import annotations

import datetime as dt
import socket

import pandas as pd
import pytest

import trade_store
from analysis.lab import books as B
from scripts import lab_close_pick as cp
from scripts import lab_daily as ld

MON, TUE, WED = dt.date(2026, 12, 7), dt.date(2026, 12, 8), dt.date(2026, 12, 9)
BOOK = next(b for b in B.BOOKS if b.at_close)


def _at(day, hh, mm):
    return dt.datetime(day.year, day.month, day.day, hh, mm, tzinfo=cp.IST)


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
    trade_store.ensure_schema()
    from lab_app import common
    common.enable_lab_storage()
    monkeypatch.setattr(common, "today_ist", lambda: TUE)


def _row(t, vol20=1e5):
    return {"ticker": t, "price": 100.0, "vol20": vol20, "buckets": [],
            "score": {"total": 70, "action": "BUY", "stage": 2, "reasons": ["x"]}}


def _q(price=104.0, prev=100.0, hi=104.2, lo=99.0, vol=2e5, **kw):
    return dict(price=price, prev_close=prev, high=hi, low=lo, volume=vol, **kw)


QUOTES = {"A.NS": _q(), "B.NS": _q(vol=3e5),                # both pass; B on more volume
          "C.NS": _q(price=101.0),                           # closing low in the day's range
          "D.NS": _q(vol=1.2e5),                             # volume too low
          "E.NS": _q(price=99.5, prev=100.0, lo=98.0, hi=99.6),   # down on the day
          "F.NS": _q(eod=True),                              # not a live quote
          "G.NS": _q()}                                      # not a Nifty 500 member
MEMBERS = {"A.NS", "B.NS", "C.NS", "D.NS", "E.NS", "F.NS"}


def test_pick_rule():
    rows = [_row(t) for t in QUOTES]
    got = cp.pick(rows, QUOTES, MEMBERS)
    assert [p["ticker"] for p in got] == ["B.NS", "A.NS"]
    assert got[0]["vol_x"] == 3.0 and got[0]["place"] >= 0.9
    assert cp.pick([_row("A.NS", vol20=None)], QUOTES, MEMBERS) == []


def _save_scan(day=MON):
    from lab_app import common
    common.save_scan({"rows": [_row(t) for t in QUOTES]}, day)


def _orders():
    return trade_store.kv_get(BOOK.orders_key, [], user_id=cp.KV_USER) or []


def test_skips_outside_the_window_and_on_a_stale_scan():
    _save_scan()
    q = lambda ts: QUOTES  # noqa: E731
    for when in (_at(TUE, 15, 0), _at(TUE, 15, 31), _at(TUE, 10, 0)):   # never from the final close
        assert "outside" in cp.run(now=when, quotes_fn=q, members=MEMBERS)["skipped"]
    assert _orders() == []
    _save_scan(day=dt.date(2026, 12, 4))   # Friday's scan on Tuesday: yesterday's volumes are missing
    out = cp.run(now=_at(TUE, 15, 16), quotes_fn=q, members=MEMBERS)
    assert "no lab scan" in out["skipped"] and _orders() == []
    from lab_app import common
    common.save_scan({"rows": [dict(_row(t), vol20=None) for t in QUOTES]}, MON)   # scan saved before vol20 existed
    assert "no 20-day volumes" in cp.run(now=_at(TUE, 15, 16), quotes_fn=q, members=MEMBERS)["skipped"]


def test_run_places_close_orders_and_ledger_calls_once():
    _save_scan()
    out = cp.run(now=_at(TUE, 15, 16), quotes_fn=lambda ts: QUOTES, members=MEMBERS)
    assert out["picked"] == ["B.NS", "A.NS"]
    o = _orders()
    assert [x["ticker"] for x in o] == ["B.NS", "A.NS"] and all(x["fill"] == "close" for x in o)
    assert o[0]["qty"] == int(B.CAPITAL / BOOK.max_open // 104.0) and o[0]["logged_date"] == TUE.isoformat()
    assert "strong close at 15:16" in o[0]["why"]["rule"]
    assert trade_store.kv_get(cp.LAST_KEY, None, user_id=cp.KV_USER)["picked"] == ["B.NS", "A.NS"]
    from analysis import verdict_ledger as vl
    led = vl.load_ledger()
    assert set(led["ticker"]) == {"A.NS", "B.NS"}
    cp.run(now=_at(TUE, 15, 25), quotes_fn=lambda ts: QUOTES, members=MEMBERS)   # a re-run adds nothing
    assert len(_orders()) == 2


def _bars(o=100.0, c=104.0):
    idx = pd.bdate_range(end=WED, periods=5)
    df = pd.DataFrame({"Open": 100.0, "High": 105.0, "Low": 99.0, "Close": 100.0, "Volume": 1e5}, index=idx)
    df.loc[pd.Timestamp(TUE), ["Close"]] = c
    df.loc[pd.Timestamp(WED), ["Open"]] = 106.0
    return df


def test_fill_at_close():
    order = {"logged_date": TUE.isoformat()}
    bars = _bars()
    assert ld.fill_at_close(order, bars, WED) == {"status": "filled", "fill_date": TUE, "fill_price": 104.0,
                                                  "at_open": False, "exit_reason": None}
    assert ld.fill_at_close(order, bars[bars.index < pd.Timestamp(TUE)], TUE)["status"] == "pending"
    assert ld.fill_at_close(order, bars.drop(pd.Timestamp(TUE)), WED)["status"] == "lapsed"


def test_bought_at_the_close_sold_at_the_next_open():
    _save_scan()
    cp.run(now=_at(TUE, 15, 16), quotes_fn=lambda ts: QUOTES, members=MEMBERS)
    bars = _bars()
    tue = lambda t: bars[bars.index <= pd.Timestamp(TUE)]  # noqa: E731
    ld.fill_and_manage(TUE, {}, tue, books=[BOOK])
    open_ = ld._book_open(trade_store, BOOK)
    assert {t["ticker"] for t in open_} == {"A.NS", "B.NS"}
    assert all(float(t["price"]) == 104.0 and str(t["timestamp"]).endswith("15:30:00") for t in open_)
    assert _orders() == []
    ld.fill_and_manage(WED, {}, lambda t: bars, books=[BOOK])
    assert ld._book_open(trade_store, BOOK) == []
    done = ld._book_trades(trade_store, BOOK)
    assert set(done["exit_price"].astype(float)) == {106.0}
    assert all("next open" in r for r in done["exit_reason"])


def test_book_rules():
    assert B.entry_rule(BOOK, _row("A.NS")) is None   # the evening run never picks for it
    bar = pd.Series({"Open": 106.0, "High": 107.0, "Low": 98.0, "Close": 99.0})
    tr = {"timestamp": f"{TUE.isoformat()}T15:30:00", "price": 104.0, "sl": None, "tp": None}
    assert B.exit_on_bar(BOOK, tr, bar, TUE) is None
    assert B.exit_on_bar(BOOK, tr, bar, WED)[0] == 106.0
