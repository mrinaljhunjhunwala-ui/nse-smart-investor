"""
FIX LEDGER-STARVE: backfill_returns() used to take the max_rows NEWEST rows
needing work. Scan pages log 30-60 rows a day, so those were always too recent
for any horizon — production showed "200 scanned, 0 updated" on every
Calibration visit while ~430 older rows never got a 1d/5d return.
"""
from __future__ import annotations

import datetime as dt
import os
import sqlite3
import sys

import pandas as pd

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import trade_store  # noqa: E402
from analysis import verdict_ledger as vl  # noqa: E402

TODAY = dt.date(2026, 9, 25)          # last closed session (Fri)
OLD = dt.date(2026, 9, 8)             # 1d and 5d horizons reached, 20d not


def _history(ticker):
    idx = pd.bdate_range("2026-08-01", TODAY)
    close = [100.0 + i for i in range(len(idx))]
    return pd.DataFrame({"Close": close}, index=idx)


def _seed(rows):
    vl.ensure_schema()
    with sqlite3.connect(trade_store._SQLITE_PATH) as con:
        con.executemany(
            "INSERT INTO verdict_log (logged_at, logged_date, ticker, entry_price, "
            "verdict, horizon, source) VALUES (?,?,?,?,?,?,?)",
            rows,
        )


def _fwd():
    with sqlite3.connect(trade_store._SQLITE_PATH) as con:
        return con.execute(
            "SELECT v.ticker, r.price_1d, r.price_5d, r.price_20d "
            "FROM verdict_log v JOIN verdict_forward_returns r ON r.verdict_log_id = v.id"
        ).fetchall()


def _patch(monkeypatch):
    monkeypatch.setattr(vl, "last_closed_session", lambda now=None: TODAY)
    monkeypatch.setattr(vl, "_fetch_history", _history)


def test_old_eligible_rows_are_not_starved_by_fresh_rows(monkeypatch):
    _patch(monkeypatch)
    fresh = [(f"2026-09-25T20:{i // 60:02d}:{i % 60:02d}", "2026-09-25", f"NEW{i}.NS",
              100.0, "WATCH", "medium", "tomorrow_watchlist") for i in range(250)]
    old = [(f"2026-09-08T20:00:0{i}", OLD.isoformat(), f"OLD{i}.NS",
            100.0, "WATCH", "medium", "tomorrow_watchlist") for i in range(5)]
    _seed(old + fresh)

    stats = vl.backfill_returns(max_rows=200)

    assert stats["updated"] == 5, stats
    assert stats["scanned"] == 5            # fresh rows never enter the batch
    filled = {t: (p1, p5, p20) for t, p1, p5, p20 in _fwd()}
    assert set(filled) == {f"OLD{i}.NS" for i in range(5)}
    assert all(p1 is not None and p5 is not None and p20 is None for p1, p5, p20 in filled.values())


def test_rows_with_only_unreached_gaps_are_skipped(monkeypatch):
    _patch(monkeypatch)
    _seed([("2026-09-08T20:00:00", OLD.isoformat(), "OLD.NS", 100.0, "WATCH", "medium", "x")])
    assert vl.backfill_returns()["updated"] == 1
    # 1d/5d now filled; 20d/60d/250d are the only gaps and none is reached
    assert vl.backfill_returns() == {"scanned": 0, "updated": 0, "tickers_fetched": 0,
                                       "skipped_no_entry_bar": 0, "nifty_missing": 0}


def test_max_rows_still_caps_the_batch(monkeypatch):
    _patch(monkeypatch)
    _seed([(f"2026-09-08T20:00:{i:02d}", OLD.isoformat(), f"OLD{i}.NS",
            100.0, "WATCH", "medium", "x") for i in range(12)])
    assert vl.backfill_returns(max_rows=5)["updated"] == 5
    assert vl.backfill_returns(max_rows=5)["updated"] == 5
    assert vl.backfill_returns(max_rows=5)["updated"] == 2


# ── Retry cap for dead tickers (backfill_misses) ─────────────────────────────

def _misses():
    with sqlite3.connect(trade_store._SQLITE_PATH) as con:
        return dict(con.execute("SELECT ticker, backfill_misses FROM verdict_log").fetchall())


def _seed_one(ticker):
    _seed([("2026-09-08T20:00:00", OLD.isoformat(), ticker, 100.0, "WATCH", "medium", "x")])


def test_dead_ticker_is_retired_after_max_misses(monkeypatch):
    _patch(monkeypatch)
    monkeypatch.setattr(vl, "_fetch_history",
                        lambda t: None if t == "DEAD.NS" else _history(t))
    _seed_one("DEAD.NS")
    for _ in range(vl._MAX_BACKFILL_MISSES):
        assert vl.backfill_returns()["scanned"] == 1
    assert _misses()["DEAD.NS"] == vl._MAX_BACKFILL_MISSES
    # retired: no longer selected, so no more fetches for it
    assert vl.backfill_returns()["scanned"] == 0


def test_outage_does_not_count_misses(monkeypatch):
    _patch(monkeypatch)
    monkeypatch.setattr(vl, "_fetch_history", lambda t: None)   # NIFTY down too
    _seed_one("LIVE.NS")
    for _ in range(vl._MAX_BACKFILL_MISSES + 2):
        vl.backfill_returns()
    assert _misses()["LIVE.NS"] in (0, None)


def test_stale_history_counts_but_eod_lag_does_not(monkeypatch):
    _patch(monkeypatch)
    # EOD lag: the provider hasn't published TODAY's bar yet — for NIFTY or
    # the ticker. A row logged the session before has its 1d target == TODAY,
    # so there is no bar to fill, but the ticker is as fresh as NIFTY.
    lagged_end = dt.date(2026, 9, 24)

    def _hist(t):
        df = _history(t)
        if t == "STALE.NS":                           # delisted: stops at its logged date
            return df[df.index.date <= OLD]
        return df[df.index.date <= lagged_end]        # NIFTY + LAG.NS lag equally

    monkeypatch.setattr(vl, "_fetch_history", _hist)
    _seed_one("STALE.NS")
    _seed([("2026-09-24T20:00:00", "2026-09-24", "LAG.NS", 100.0, "WATCH", "medium", "x")])
    stats = vl.backfill_returns()
    m = _misses()
    assert stats["scanned"] == 2 and stats["updated"] == 0
    assert m["STALE.NS"] == 1
    assert m["LAG.NS"] in (0, None)


def test_healthy_ticker_never_accrues_misses(monkeypatch):
    _patch(monkeypatch)
    _seed_one("OK.NS")
    vl.backfill_returns()
    vl.backfill_returns()
    assert _misses()["OK.NS"] in (0, None)


def test_ticker_one_session_behind_nifty_is_never_retired(monkeypatch):
    """Slower provider tier: the ticker's feed runs a session behind NIFTY's."""
    _patch(monkeypatch)

    def _hist(t):
        df = _history(t)
        return df if t == vl.NIFTY_BENCH else df.iloc[:-1]      # ends Thu, NIFTY Fri

    monkeypatch.setattr(vl, "_fetch_history", _hist)
    # 1d target is Fri (TODAY) — the lagging feed has no bar for it yet
    _seed([("2026-09-24T20:00:00", "2026-09-24", "SLOW.NS", 100.0, "WATCH", "medium", "x")])
    for _ in range(vl._MAX_BACKFILL_MISSES * 2):
        assert vl.backfill_returns()["scanned"] == 1               # still retried
    assert _misses()["SLOW.NS"] in (0, None)


def test_successful_fill_resets_misses(monkeypatch):
    _patch(monkeypatch)
    _seed_one("FLAKY.NS")
    with sqlite3.connect(trade_store._SQLITE_PATH) as con:
        con.execute("UPDATE verdict_log SET backfill_misses = 4 WHERE ticker = 'FLAKY.NS'")
    assert vl.backfill_returns()["updated"] == 1
    assert _misses()["FLAKY.NS"] == 0


# ── Audit 2026-12-06 #1 / #3 / #4 ────────────────────────────────────────────

def _fwd_full(ticker):
    with sqlite3.connect(trade_store._SQLITE_PATH) as con:
        return con.execute(
            "SELECT r.price_1d, r.ret_1d, r.nifty_ret_1d, r.price_5d, r.ret_5d, r.nifty_ret_5d "
            "FROM verdict_log v JOIN verdict_forward_returns r ON r.verdict_log_id = v.id "
            "WHERE v.ticker = ?", (ticker,)).fetchone()


def test_no_stock_return_without_nifty_then_nifty_filled_later(monkeypatch):
    _patch(monkeypatch)
    nifty_up = {"ok": False}
    monkeypatch.setattr(vl, "_fetch_history",
                        lambda t: None if (t == vl.NIFTY_BENCH and not nifty_up["ok"]) else _history(t))
    _seed_one("A.NS")
    stats = vl.backfill_returns()
    assert stats["updated"] == 0 and stats["nifty_missing"] >= 2
    assert _fwd_full("A.NS") is None                   # nothing half-written
    nifty_up["ok"] = True
    assert vl.backfill_returns()["updated"] == 1
    row = _fwd_full("A.NS")
    assert None not in row


def test_existing_row_missing_nifty_is_refilled_without_touching_price(monkeypatch):
    _patch(monkeypatch)
    _seed_one("B.NS")
    with sqlite3.connect(trade_store._SQLITE_PATH) as con:
        vid = con.execute("SELECT id FROM verdict_log WHERE ticker='B.NS'").fetchone()[0]
        con.execute("INSERT INTO verdict_forward_returns (verdict_log_id, checked_at, price_1d, ret_1d) "
                    "VALUES (?, 'x', 999.0, 7.0)", (vid,))
    vl.backfill_returns()
    p1, r1, n1, *_ = _fwd_full("B.NS")
    assert (p1, r1) == (999.0, 7.0) and n1 is not None


def test_stock_bar_far_after_target_stays_pending_and_nifty_uses_stock_bar_date(monkeypatch):
    _patch(monkeypatch)

    def _hist(t):
        df = _history(t)
        if t == "GAP.NS":      # suspended 9-21 Sep: next bar is >2 sessions after the 1d/5d targets
            d = df.index.date
            return df[(d <= OLD) | (d >= dt.date(2026, 9, 22))]
        if t == "LATE.NS":     # no bar on the 1d target (9 Sep), next is 10 Sep
            return df[df.index.date != dt.date(2026, 9, 9)]
        return df

    monkeypatch.setattr(vl, "_fetch_history", _hist)
    _seed_one("GAP.NS")
    _seed_one("LATE.NS")
    vl.backfill_returns()
    assert _fwd_full("GAP.NS") is None
    p1, r1, n1, *_ = _fwd_full("LATE.NS")
    nifty = _history(vl.NIFTY_BENCH)["Close"]
    entry = float(nifty.loc[pd.Timestamp(OLD)])
    # NIFTY priced on the stock's bar date (10 Sep), not on the target (9 Sep)
    assert n1 == round((float(nifty.loc[pd.Timestamp("2026-09-10")]) / entry - 1) * 100, 4)


def test_retired_row_settles_at_last_known_close(monkeypatch):
    _patch(monkeypatch)
    last = dt.date(2026, 9, 10)                         # stopped trading 2 sessions after logging
    monkeypatch.setattr(vl, "_fetch_history",
                        lambda t: _history(t)[_history(t).index.date <= last] if t == "DEL.NS" else _history(t))
    _seed_one("DEL.NS")
    with sqlite3.connect(trade_store._SQLITE_PATH) as con:
        con.execute("UPDATE verdict_log SET backfill_misses = ?", (vl._MAX_BACKFILL_MISSES,))
    assert vl.settle_retired_rows()["settled"] == 1
    p1, r1, n1, p5, r5, n5 = _fwd_full("DEL.NS")
    assert p1 is None                                   # 1d target (9 Sep) was traded: not this pass's job
    h = _history("X")["Close"]
    assert p5 == float(h.loc[pd.Timestamp(last)])       # held flat at the last close
    assert r5 == round((p5 / float(h.loc[pd.Timestamp(OLD)]) - 1) * 100, 4)
    assert n5 is not None
    led = vl.load_ledger()
    assert vl.is_retired(led).all()
    assert vl.settle_retired_rows()["settled"] == 0     # fills only what is missing
