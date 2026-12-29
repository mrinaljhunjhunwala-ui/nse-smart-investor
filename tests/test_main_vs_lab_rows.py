"""Calibration scorecard: Main's and Lab's calls side by side over the same days."""
import sqlite3

import pandas as pd

import trade_store
from analysis import app_scorecard as sc
from analysis import verdict_ledger as vl
from analysis.lab import ledger_read


def _main_ledger():
    def row(day, ticker, source="shadow_auto", bucket=None, ret=1.3):
        return {"logged_date": day, "ticker": ticker, "verdict": "BUY", "source": source, "bucket": bucket,
                "ret_5d": ret, "ew_ret_5d": 1.0, "ew_ret_20d": None, "ew_ret_60d": None, "ew_ret_250d": None}
    return pd.DataFrame([row("2026-12-01", "OLD.NS", ret=50.0),            # before the Lab began
                         row("2026-12-10", "M.NS"),
                         row("2026-12-10", "W.NS", "tomorrow_watchlist", "breakout", 3.3)])


def test_lab_ledger_is_read_and_compared_over_the_same_days(tmp_path, monkeypatch):
    main_path = str(tmp_path / "trades.db")
    monkeypatch.setattr(trade_store, "_SQLITE_PATH", str(tmp_path / "lab_trades.db"))
    vl.ensure_schema()
    with sqlite3.connect(trade_store._SQLITE_PATH) as con:
        for ticker, source, ret, tag in (("L.NS", "lab_top_picks", 4.3, None),
                                         ("B.NS", "lab_tomorrow_watchlist", 2.3, "tw:breakout")):
            cur = con.execute("INSERT INTO verdict_log (logged_at, logged_date, ticker, verdict, source) "
                              "VALUES ('2026-12-10T16:00', '2026-12-10', ?, 'BUY', ?)", (ticker, source))
            con.execute("INSERT INTO verdict_forward_returns (verdict_log_id, ret_5d) VALUES (?, ?)",
                        (cur.lastrowid, ret))
            if tag:
                con.execute("INSERT INTO verdict_signal_tags (verdict_log_id, tag) VALUES (?, ?)",
                            (cur.lastrowid, tag))
    monkeypatch.setattr(trade_store, "_SQLITE_PATH", main_path)

    lab = ledger_read.lab_ledger(_main_ledger())
    assert sorted(lab["ticker"]) == ["B.NS", "L.NS"] and set(lab["ew_ret_5d"]) == {1.0}
    rows = {r["source"]: r["w1"] for r in sc.main_vs_lab_rows(_main_ledger(), lab)}
    assert list(rows) == ["Same days · BUY calls · Main", "Same days · BUY calls · Lab",
                          "Same days · Watchlist breakouts · Main", "Same days · Watchlist breakouts · Lab"]
    got = {k: (v["n"], round(v["diff"], 2)) for k, v in rows.items()}
    assert got == {"Same days · BUY calls · Main": (1, 0.0),          # 1.3 - 0.3 charges - 1.0
                   "Same days · BUY calls · Lab": (1, 3.0),
                   "Same days · Watchlist breakouts · Main": (1, 2.0),
                   "Same days · Watchlist breakouts · Lab": (1, 1.0)}


def test_no_lab_storage_gives_no_rows(tmp_path, monkeypatch):
    monkeypatch.setattr(trade_store, "_SQLITE_PATH", str(tmp_path / "trades.db"))
    assert ledger_read.lab_ledger(_main_ledger()).empty
    assert sc.main_vs_lab_rows(_main_ledger(), pd.DataFrame()) == []
