"""
Verdict Calibration page renders its new sections (pre-registered test, day
columns, regime split) against a SEEDED ledger — the generic page smoke test
hits an empty ledger and stops before any of them.
"""
from __future__ import annotations

import os
import socket
import sqlite3
import sys

import pytest
from streamlit.testing.v1 import AppTest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import trade_store  # noqa: E402
from analysis import verdict_ledger as vl  # noqa: E402

_PAGE = os.path.join(_ROOT, "dashboard", "pages", "10_verdict_calibration.py")


@pytest.fixture
def offline(monkeypatch):
    def _blocked(*a, **k):
        raise OSError("network blocked")
    monkeypatch.setattr(socket.socket, "connect", _blocked)
    monkeypatch.setattr(socket, "create_connection", _blocked)
    monkeypatch.setattr(vl, "_fetch_history", lambda t: None)


def _seed():
    vl.ensure_schema()
    with sqlite3.connect(trade_store._SQLITE_PATH) as con:
        for d in range(1, 11):
            for i in range(3):
                day = f"2026-08-{d + 10:02d}"
                cur = con.execute(
                    "INSERT INTO verdict_log (logged_at, logged_date, ticker, entry_price, verdict, "
                    "conviction, horizon, composite_action, source) VALUES (?,?,?,?,?,?,?,?,?)",
                    (f"{day}T20:00:0{i}", day, f"T{d}{i}.NS", 100.0,
                     "STRONG BUY" if i == 0 else "BUY", 90, "medium", "BUY", "shadow_auto"))
                con.execute(
                    "INSERT INTO verdict_forward_returns (verdict_log_id, price_1d, ret_1d, "
                    "nifty_ret_1d, price_5d, ret_5d, nifty_ret_5d, price_20d, ret_20d, nifty_ret_20d) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (cur.lastrowid, 101, 1.0, 0.5, 102, 2.0, 1.0, 97, -3.0, -5.0))


def test_calibration_page_renders_new_sections(offline):
    _seed()
    at = AppTest.from_file(_PAGE, default_timeout=120).run()
    assert not at.exception, at.exception
    text = " ".join(str(m.value) for m in (*at.markdown, *at.caption, *at.info))
    assert "Pre-registered evidence test" in text
    assert "Last 5 trading days" in text                  # owner 2026-12-13 BUY table
    assert any("Avg % after charges" in df.value.columns for df in at.dataframe)
    assert "Not enough data yet" in text                   # 30 verdicts < 150
    assert "By market regime" in text
    assert "counting each of the" in text                  # day-based interpretation line
    frames = [df.value for df in at.dataframe]
    assert any("Days" in f.columns and "Wilson lower (days) vs NIFTY %" in f.columns
               for f in frames)
    assert any("NIFTY regime" in f.columns for f in frames)
    assert any("α vs sector %" in f.columns and "Wilson lower (days) vs sector %" in f.columns
               for f in frames)
    assert "vs sector" in text


def test_changes_panel_lists_before_and_after(offline):
    _seed()
    at = AppTest.from_file(_PAGE, default_timeout=120).run()
    assert not at.exception, at.exception
    assert any("was meant to do" in e.label for e in at.expander)
    changes = [df.value for df in at.dataframe if list(df.value.columns) == ["Date", "Before", "Now"]]
    assert changes and len(changes[0]) >= 9
    assert changes[0]["Date"].is_monotonic_increasing          # dated, append-only history


def test_stale_ledger_module_is_reloaded_not_crashed(offline, monkeypatch):
    """Simulate Streamlit Cloud keeping the pre-deploy module in memory."""
    _seed()
    monkeypatch.delattr(vl, "backfill_sector_returns")
    at = AppTest.from_file(_PAGE, default_timeout=120).run()
    assert not at.exception, at.exception
    text = " ".join(str(c.value) for c in at.caption)
    assert "refreshed after an app update" in text
    assert hasattr(vl, "backfill_sector_returns")                # reload restored it


def test_unrecoverable_stale_module_hides_new_sections(offline, monkeypatch):
    _seed()
    import importlib

    def _reload_without(mod):
        if hasattr(mod, "regime_calibration"):
            delattr(mod, "regime_calibration")
        return mod
    monkeypatch.delattr(vl, "regime_calibration")
    monkeypatch.setattr(importlib, "reload", _reload_without)
    at = AppTest.from_file(_PAGE, default_timeout=120).run()
    assert not at.exception, at.exception
    assert any("still running older calibration code" in str(w.value) for w in at.warning)
    text = " ".join(str(m.value) for m in (*at.markdown, *at.caption))
    assert "Pre-registered evidence test" not in text and "By market regime" not in text


def test_source_filter_narrows_the_tables(offline):
    _seed()                                              # 30 shadow_auto rows
    with sqlite3.connect(trade_store._SQLITE_PATH) as con:
        for i in range(4):
            cur = con.execute(
                "INSERT INTO verdict_log (logged_at, logged_date, ticker, entry_price, verdict, "
                "conviction, horizon, composite_action, source) VALUES (?,?,?,?,?,?,?,?,?)",
                (f"2026-08-12T20:00:1{i}", "2026-08-12", f"W{i}.NS", 100.0, "BUY", 60,
                 "medium", "WATCH", "tomorrow_watchlist"))
            con.execute("INSERT INTO verdict_forward_returns (verdict_log_id, ret_20d, nifty_ret_20d) "
                        "VALUES (?,?,?)", (cur.lastrowid, 3.0, 1.0))
    at = AppTest.from_file(_PAGE, default_timeout=120).run()
    assert not at.exception, at.exception
    src = next(s for s in at.selectbox if s.key == "_cal_source")
    assert set(src.options[1:]) >= {"Shadow trades (auto) (30)", "Tomorrow's Watchlist (4)"}

    def _verdict_n(app):
        f = next(d.value for d in app.dataframe if "verdict" in d.value.columns)
        return int(f["N"].sum())

    assert _verdict_n(at) == 34
    src.set_value("tomorrow_watchlist").run()
    assert not at.exception, at.exception
    assert _verdict_n(at) == 4
    text = " ".join(str(m.value) for m in at.caption)
    assert "Scored on **all sources**" in text            # evidence test keeps its scope


def test_simple_scoreboard_shows_live_months_and_stock_names(offline, monkeypatch):
    """Owner, 28 Dec 2026: Main, Lab and Steady climbers against the average stock, with the stocks behind it."""
    import streamlit as st
    st.cache_data.clear()      # the ledger read is cached per process; another test may have filled it
    _seed()
    from analysis.lab.books import BOOKS, CAPITAL
    main_path = trade_store._SQLITE_PATH
    with sqlite3.connect(main_path) as con:
        for d in range(1, 11):
            con.execute("INSERT INTO universe_ew_returns (logged_date, ew_ret_5d) VALUES (?, ?)",
                        (f"2026-08-{d + 10:02d}", 4.7))       # calls: 2.0 - 0.3 charges = 3 behind
    folder, name = os.path.split(main_path)
    monkeypatch.setattr(trade_store, "_SQLITE_PATH", os.path.join(folder, "lab_" + name))
    trade_store.kv_set("lab_books_daily", {
        "2026-08-14": {"books": {"main": CAPITAL, "steady": CAPITAL}, "avg_stock": 100.0},
        "2026-08-31": {"books": {"main": CAPITAL * 1.02, "steady": CAPITAL * 0.97}, "avg_stock": 98.0}},
        user_id="_system")
    trade_store.kv_set("lab_scan_latest", {"rows": [{"ticker": "WINX.NS", "price": 110.0}]}, user_id="_system")
    steady_book = next(b for b in BOOKS if b.key == "steady")
    trade_store.ensure_schema()
    with sqlite3.connect(trade_store._SQLITE_PATH) as con:
        con.execute("INSERT INTO trades (account, ticker, strategy, price, quantity, timestamp) "
                    "VALUES (?, 'WINX.NS', ?, 100, 1000, '2026-08-17T09:15:00')",
                    (steady_book.account, steady_book.strategy))
    vl.ensure_schema()
    with sqlite3.connect(trade_store._SQLITE_PATH) as con:
        cur = con.execute("INSERT INTO verdict_log (logged_at, logged_date, ticker, verdict, source) VALUES "
                          "('2026-08-11T16:00', '2026-08-11', 'LABX.NS', 'BUY', 'lab_top_picks')")
        con.execute("INSERT INTO verdict_forward_returns (verdict_log_id, ret_5d) VALUES (?, 9.0)",
                    (cur.lastrowid,))                        # 9.0 - 0.3 charges - 4.7 = 4 ahead
    monkeypatch.setattr(trade_store, "_SQLITE_PATH", main_path)
    assert len(trade_store.lab_trades(steady_book.strategy)) == 1
    assert trade_store.lab_trades("nothing").empty and len(trade_store.lab_calls()) == 1

    at = AppTest.from_file(_PAGE, default_timeout=120).run()
    assert not at.exception, at.exception
    text = " ".join(str(m.value) for m in at.markdown)
    assert "Did it beat the average stock?" in text
    assert "−₹3" in text and "+₹4" in text and "−₹1" in text   # Main, Lab, Steady climbers
    assert "Measured differently" in text and "LABX" in text
    assert "WINX" in text and "10 up" not in text
