"""Paper Trades: Closed Trade History grid with a filter dropdown per column (Dec 2026)."""
from __future__ import annotations

import time
import os
import socket

import pytest
from streamlit.testing.v1 import AppTest

_PAGE = os.path.join(os.path.dirname(__file__), "..", "dashboard", "pages", "07_paper_trades.py")


@pytest.fixture
def store(tmp_path, monkeypatch):
    import trade_store
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(trade_store, "_SQLITE_PATH", str(tmp_path / "grid.db"))
    monkeypatch.setattr(socket.socket, "connect", lambda *a, **k: (_ for _ in ()).throw(OSError("blocked")))
    trade_store.ensure_schema()
    # Exit stamps with and without microseconds, as in the live DB
    a = trade_store.open_trade("SGMART.NS", 902.45, 54, 810.46, 1116.07, timestamp="2026-11-11T01:52:57.9")
    trade_store.close_trade(a, 1150.0, "Gapped above target", exit_time="2026-11-23T15:30:00")
    b = trade_store.open_trade("DHANBANK.NS", 42.84, 1086, 38.24, 54.66, timestamp="2026-11-17T02:08:36.1")
    trade_store.close_trade(b, 38.24, "Stop-loss hit", exit_time="2026-11-23T15:30:00")
    c = trade_store.open_trade("PHOENIXLTD.NS", 2229.0, 36, 2092.13, 2539.86, timestamp="2026-11-18T01:51:31.2")
    trade_store.close_trade(c, 2539.86, "Target hit", exit_time="2026-12-01T13:31:26.644984")
    return trade_store


def test_history_grid_lists_every_trade_and_filters(store):
    at = AppTest.from_file(_PAGE, default_timeout=120)
    at.session_state["_pin_unlocked_at_my_portfolio"] = time.time()
    at.run()
    assert not at.exception
    grid = at.dataframe[0].value
    assert grid["Stock"].iloc[0] == "PHOENIXLTD"                                # newest exit first
    assert set(grid["Stock"].iloc[1:]) == {"SGMART", "DHANBANK"}               # same 23 Nov exit
    assert grid["Closed"].notna().all()
    at.multiselect(key="pt_hist_f_Result").set_value(["Loss"]).run()
    assert list(at.dataframe[0].value["Stock"]) == ["DHANBANK"]


def test_top_setups_win_rate_is_not_rounded_to_0_or_100(store):
    # Same setup, 1 win + 1 loss: was shown as "100% WR" (mean rounded before × 100)
    for px in (110.0, 95.0):
        t = store.open_trade("ABC.NS", 100.0, 10, 90.0, 120.0, reason="Top Pick: healthy setup — good")
        store.close_trade(t, px, "test", exit_time="2026-11-20T15:30:00")
    at = AppTest.from_file(_PAGE, default_timeout=120)
    at.session_state["_pin_unlocked_at_my_portfolio"] = time.time()
    at.run()
    text = " ".join(m.value for m in at.markdown)
    assert "2 trades · 50% WR" in text
