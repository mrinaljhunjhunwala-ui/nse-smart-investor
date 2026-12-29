"""tests/test_lab_app.py — the separate lab app (lab_app/).

Smoke: every lab page renders with the network blocked, whether or not
analysis/lab exists. Separation: lab writes never touch the main app's storage.
"""
from __future__ import annotations

import glob
import os
import socket
import sqlite3
import sys
import types

import pandas as pd
import pytest
from streamlit.testing.v1 import AppTest

import trade_store

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_PAGES = sorted(glob.glob(os.path.join(_ROOT, "lab_app", "pages", "*.py")))
_PAGES = [p for p in _PAGES if not p.endswith("__init__.py")]


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def _blocked(*a, **k):
        raise OSError("network blocked for lab smoke test")
    monkeypatch.setattr(socket.socket, "connect", _blocked)
    monkeypatch.setattr(socket, "create_connection", _blocked)


@pytest.fixture(autouse=True)
def _restore_store(monkeypatch):
    # enable_lab_storage swaps module globals; monkeypatch puts them back.
    monkeypatch.setattr(trade_store, "_SQLITE_PATH", trade_store._SQLITE_PATH)
    monkeypatch.setattr(trade_store, "_database_url", trade_store._database_url)
    monkeypatch.delenv("LAB_MODE", raising=False)
    import streamlit as st
    st.cache_data.clear()   # lab_scan is cached; fake vs missing lab module must not leak


def _fake_lab(monkeypatch):
    """A stand-in analysis.lab so pages render their full path without the real module."""
    score = {"total": 72, "stage": 2, "action": "BUY", "reasons": ["Uptrend", "Near 52w high"],
             "parts": {k: 14 for k in ("trend_stage", "rel_strength", "high_tight", "volume", "momentum")},
             "coverage": 1.0}
    s100 = types.SimpleNamespace(cross_sectional_rs=lambda closes: {t: 80.0 for t in closes},
                                 score_stock_100=lambda df, rs_pct=None, sector_rs_pct=None: dict(score))
    rules = types.SimpleNamespace(classify=lambda df, s: [{"bucket": "breakout", "reason": "Closed at a new high"}])
    pkg = types.ModuleType("analysis.lab")
    pkg.score100, pkg.watchlist_rules = s100, rules
    monkeypatch.setitem(sys.modules, "analysis.lab", pkg)
    monkeypatch.setitem(sys.modules, "analysis.lab.score100", s100)
    monkeypatch.setitem(sys.modules, "analysis.lab.watchlist_rules", rules)
    import data.fetcher
    df = pd.DataFrame({"Close": [100.0, 101.0, 102.0], "Volume": [1, 1, 1]})
    monkeypatch.setattr(data.fetcher, "fetch_single", lambda t, period="1y", interval="1d": df)
    import data.universe
    monkeypatch.setattr(data.universe, "get_universe", lambda level="nifty50": ["AAA.NS", "BBB.NS"])


def test_lab_has_exactly_seven_pages():
    from lab_app.common import GROUPS, PAGES
    assert len(PAGES) == 7 and len(_PAGES) == 7
    assert sorted(p for _, ps in GROUPS for p in ps) == sorted(p for p, _, _ in PAGES)   # every page in the nav


@pytest.mark.parametrize("with_lab", [False, True], ids=["no_lab_module", "fake_lab_module"])
@pytest.mark.parametrize("page", _PAGES, ids=[os.path.basename(p) for p in _PAGES])
def test_lab_page_renders(page, with_lab, monkeypatch):
    if with_lab:
        _fake_lab(monkeypatch)
    else:
        monkeypatch.setitem(sys.modules, "analysis.lab", None)   # import fails
    at = AppTest.from_file(page, default_timeout=120)
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    assert any("Experimental lab score" in m.value for m in at.markdown)   # the subtitle under the title
    assert any("page-title-serif" in m.value for m in at.markdown)          # the main app's title style


def test_live_scan_wide_universe_and_industry_term(monkeypatch):
    _fake_lab(monkeypatch)
    import data.universe
    from lab_app import common
    levels, calls = [], []
    monkeypatch.setattr(data.universe, "get_universe", lambda level: levels.append(level) or ["AAA.NS", "BBB.NS"])
    s100 = sys.modules["analysis.lab.score100"]
    s100.sector_rs = lambda closes, sectors: {"AAA.NS": 30.0}
    base = s100.score_stock_100

    def score(df, rs_pct=None, sector_rs_pct=None):
        calls.append(sector_rs_pct)
        return base(df)
    s100.score_stock_100 = score
    out = common.live_scan()
    assert levels == ["niftytotalmarket"] and len(out["rows"]) == 2
    assert sorted(calls, key=str) == [30.0, None]


def test_lab_scan_prefers_saved_job_scan(monkeypatch):
    from lab_app import common
    saved = {"rows": [{"ticker": "X.NS"}], "error": None, "as_of": "2026-12-11"}
    monkeypatch.setattr(common, "saved_scan", lambda: saved)
    monkeypatch.setattr(common, "live_scan", lambda level=None: pytest.fail("should not scan live"))
    assert common.lab_scan() == saved


def test_lab_entry_runs():
    at = AppTest.from_file(os.path.join(_ROOT, "lab_app", "app.py"), default_timeout=120)
    at.run()
    assert not at.exception, [e.value for e in at.exception]


def test_lab_writes_do_not_touch_main_storage(tmp_path, monkeypatch):
    main_db = str(tmp_path / "trades.db")
    monkeypatch.setattr(trade_store, "_SQLITE_PATH", main_db)
    trade_store.ensure_schema()
    trade_store.open_trade("MAIN.NS", 100, 1, 90, 120)

    from lab_app import common
    common.enable_lab_storage()
    common.enable_lab_storage()   # idempotent: no lab_lab_ prefix
    assert trade_store._SQLITE_PATH == str(tmp_path / "lab_trades.db")
    trade_store.open_trade("LAB.NS", 50, 2, 45, 60, account="Lab")
    fv = types.SimpleNamespace(verdict="BUY", conviction=70, confidence=None, horizon="short",
                               subsystem_labels={}, limiting_gate=None, primary_reason="lab")
    from analysis import verdict_ledger as vl
    monkeypatch.setattr(vl, "_regime_at_log", lambda as_of: None)
    monkeypatch.setattr(vl, "_breadth_shadow", lambda: (None, None))
    assert vl.log_verdict(ticker="LAB.NS", final_verdict=fv, entry_price=50.0,
                          source=common.LAB_SOURCE, horizon="short")

    with sqlite3.connect(main_db) as con:
        assert [r[0] for r in con.execute("SELECT ticker FROM trades")] == ["MAIN.NS"]
        has_log = con.execute("SELECT name FROM sqlite_master WHERE name='verdict_log'").fetchone()
        assert not has_log or not con.execute("SELECT 1 FROM verdict_log").fetchone()
    with sqlite3.connect(str(tmp_path / "lab_trades.db")) as con:
        assert [r[0] for r in con.execute("SELECT ticker FROM trades")] == ["LAB.NS"]
        assert [r[0] for r in con.execute("SELECT ticker FROM verdict_log")] == ["LAB.NS"]


def test_lab_postgres_uses_lab_schema(monkeypatch):
    from lab_app import common
    monkeypatch.setattr(trade_store, "_database_url",
                        lambda: "postgresql://u:p@h/db?sslmode=require")
    monkeypatch.setattr(common, "_ensure_pg_schema", lambda url: None)
    common.enable_lab_storage()
    url = trade_store._database_url()
    assert "sslmode=require" in url and "search_path%3Dlab" in url


def test_main_store_unchanged_without_lab():
    # Main app never calls enable_lab_storage: default path/URL function untouched.
    assert not os.path.basename(trade_store._SQLITE_PATH).startswith("lab_")
    assert not getattr(trade_store._database_url, "_lab", False)


def test_basics_line_banks_get_roe_and_pb_only():
    from datetime import date

    from analysis.fundamentals.models import (BalanceSheet, CompanyFundamentals, FiscalPeriod,
                                              IncomeStatement, RatioSnapshot)
    from lab_app.common import basics_line

    def per(y):
        return FiscalPeriod(period_end=date(y, 3, 31), fiscal_year=y, period_type="annual")
    cf = CompanyFundamentals(
        symbol="X.NS", company_name="X Ltd",
        income_statements=[IncomeStatement(period=per(2026), revenue=120.0, net_income=24.0),
                           IncomeStatement(period=per(2025), revenue=100.0, net_income=20.0)],
        balance_sheets=[BalanceSheet(period=per(2026), total_equity=100.0, total_debt=50.0),
                        BalanceSheet(period=per(2025), total_equity=100.0, total_debt=40.0)],
        ratios=RatioSnapshot(pe=30.0, pb=2.5))
    assert basics_line(cf, "IT") == "ROE 24% · Sales +20% · Profit +20% · Debt/Equity 0.5 · P/E 30"
    bank = basics_line(cf, "Banking")
    assert bank == "ROE 24% · P/B 2.5" and "Debt" not in bank
    assert basics_line(None, "IT") == "No company data"


def test_experiments_page_shows_books_and_reasons(tmp_path, monkeypatch):
    """Experiments page with real book trades in a tmp lab store: leaderboard + plain-words Why."""
    import json

    from analysis.lab import book_stats as bs
    from analysis.lab.books import BOOKS
    from lab_app import common
    monkeypatch.setattr(trade_store, "_SQLITE_PATH", str(tmp_path / "trades.db"))
    common.enable_lab_storage()
    fade = next(b for b in BOOKS if b.key == "fade15")
    why = {"book": fade.name, "rule": "lab score 90 (needs 85+); action BUY; stage 2 uptrend", "logged": "2026-12-07",
           "score": {"total": 90, "action": "BUY", "stage": 2, "parts": {"momentum": 18.0}, "reasons": ["Uptrend"]},
           "fundamentals": {"roe": 30.0, "financial": False}, "market": "Nifty above its 200-day average",
           "sizing": {"how": "one slot", "sl": 85.0, "tp": None}, "filled": {"date": "2026-12-08", "price": 100.0}}
    tid = trade_store.open_trade("AAA.NS", 100.0, 500, 85.0, None, reason="Auto: " + json.dumps(why),
                                 account=fade.account, strategy=fade.strategy, timestamp="2026-12-08T09:15:00")
    trade_store.close_trade(tid, 120.0, "Score faded to 38/100 (below 40): sold at the close",
                            exit_time="2026-12-10T15:30:00")
    trade_store.open_trade("BBB.NS", 50.0, 100, 46.0, 55.0, reason="Auto: lab app pick (score 88, stage 2)",
                           account=BOOKS[0].account, strategy=BOOKS[0].strategy)
    today = common.today_ist().isoformat()
    trade_store.kv_set(bs.DAILY_KEY, {"2026-11-30": {"books": {"fade15": 1_000_000.0}, "avg_stock": 100.0},
                                      today: {"books": {"fade15": 1_009_000.0}, "avg_stock": 101.0}},
                       user_id=common.SCAN_USER)
    from analysis.lab import review as rv
    trade_store.kv_set(rv.REVIEW_KEY, {str(tid): {"label": "right", "text": "Right: made +19.6% after charges"}},
                       user_id=common.SCAN_USER)
    at = AppTest.from_file(os.path.join(_ROOT, "lab_app", "pages", "experiments.py"), default_timeout=120)
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    text = " ".join(m.value for m in at.markdown)
    assert "Rule that fired" in text and "Score faded to 38" in text and "ROE 30%" in text
    assert "**Why now**" in text and "**When to sell**" in text      # the five-question card
    assert "**Review:** Right: made +19.6%" in text and "**What this suggests:**" in text
    assert "Why bought:** Auto: lab app pick" in text           # an old trade without the reason record
    assert len(at.dataframe) == 1                                # the leaderboard
    assert "<b>AAA</b>" in text and "<b>BBB</b>" in text and "No fixed target: sells when" in text


def test_top_picks_explains_each_call(tmp_path, monkeypatch):
    """Top Picks with the real lab engine: each pick gets the five-question card."""
    from lab_app import common
    monkeypatch.setattr(trade_store, "_SQLITE_PATH", str(tmp_path / "trades.db"))
    trade_store.ensure_schema()   # the main app's own news ratings, read by the lab without writing there
    trade_store.kv_set("news_ratings", [{"symbol": "AAA", "date": common.today_ist().isoformat(), "rating": "bad",
                                         "reason": "Quarterly profit down 35%"}], user_id="_system")
    common.enable_lab_storage()
    score = {"total": 88, "action": "BUY", "stage": 2, "reasons": ["Stage 2: price above its 200-day average"],
             "parts": {"trend_stage": 18.0, "rel_strength": 16.0, "high_tight": 15.0, "volume": 8.0, "momentum": 9.0}}
    common.save_scan({"rows": [{"ticker": "AAA.NS", "price": 200.0, "buckets": [], "score": score}],
                      "market_falling": False}, common.today_ist())
    at = AppTest.from_file(os.path.join(_ROOT, "lab_app", "pages", "top_picks.py"), default_timeout=120)
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    text = " ".join(m.value for m in at.markdown)
    assert "**Explain this call**" in text and "₹170.00, 15% below" in text and "rising market" in text
    assert "Main account: hold till fade + 15% stop" in text and "face-off replay" in text   # the main account's rule
    assert "**How long to hold (lab score 85+):** Stocks like this beat the average stock most when held 4 months" in text
    assert "🔴 **Think twice: bad news:** Quarterly profit down 35%" in text
    assert "think twice before buying" in text                   # the news note, in "How this works"
    assert at.dataframe[0].value["News"].tolist() == ["🔴"]
    assert trade_store.kv_get("news_ratings", None, user_id="_system") is None   # lab storage untouched


def _one_pick(common, total=88, stage=2):
    score = {"total": total, "action": "BUY", "stage": stage, "reasons": ["Stage 2: price above its 200-day average"],
             "parts": {"trend_stage": 18.0, "rel_strength": 16.0, "high_tight": 15.0, "volume": 8.0, "momentum": 9.0}}
    row = {"ticker": "AAA.NS", "price": 200.0, "buckets": [], "score": score}
    common.save_scan({"rows": [row], "market_falling": False}, common.today_ist())
    return row


def test_paper_trade_this_queues_or_buys_into_your_picks(tmp_path, monkeypatch):
    """📝 Paper trade this: market closed = an order for the next open (the books' own way); open = buy now."""
    import json

    from analysis.lab import books as B
    from lab_app import common, trade
    monkeypatch.setattr(trade_store, "_SQLITE_PATH", str(tmp_path / "trades.db"))
    common.enable_lab_storage()
    row = _one_pick(common)
    msg = trade.place(row, 500, 200.0, now_open=False)
    assert "next session's open" in msg
    (order,) = trade_store.kv_get(B.MINE.orders_key, [], user_id=common.SCAN_USER)
    assert (order["ticker"], order["qty"], order["ref_close"], order["sl"]) == ("AAA.NS", 500, 200.0, None)
    assert order["why"]["by"] == "you" and "your pick: lab score 88" in order["why"]["rule"]
    assert trade.held_or_queued("AAA.NS") == "already ordered for the next open"

    trade.place(dict(row, ticker="BBB.NS"), 10, 300.0, now_open=True)
    t = trade_store.fetch_open("Lab").iloc[0]
    assert (t["ticker"], t["strategy"], float(t["sl"]), t["tp"]) == ("BBB.NS", B.MINE.strategy, 255.0, None)
    from analysis.lab import explain as ex
    assert ex.parse_why(t["reason"])["filled"]["price"] == 300.0   # Experiments can explain it
    assert json.loads(t["reason"][len("Auto: "):])["by"] == "you"
    assert trade.held_or_queued("BBB.NS") == "already held in the Lab account"
    note = trade.not_placed_note("BBB.NS", "already held in the Lab account")
    assert "10 shares bought" in note and "₹300.00" in note and "nothing new was bought or ordered" in note


def test_daily_job_fills_your_queued_pick(tmp_path, monkeypatch):
    """The evening job fills a queued pick at the next open with a 15% stop from the fill."""
    import datetime as dt

    from analysis.lab import books as B
    from lab_app import common, trade
    from scripts import lab_daily as ld
    monkeypatch.setattr(trade_store, "_SQLITE_PATH", str(tmp_path / "trades.db"))
    common.enable_lab_storage()
    row = _one_pick(common)
    trade.place(row, 100, 200.0, now_open=False, today=dt.date(2026, 12, 11))   # a Friday
    bars = pd.DataFrame({"Open": [199.0, 210.0], "High": [201.0, 215.0], "Low": [198.0, 208.0],
                         "Close": [200.0, 212.0], "Volume": [1, 1]}, index=pd.to_datetime(["2026-12-11", "2026-12-14"]))
    ld.fill_and_manage(dt.date(2026, 12, 14), {"AAA.NS": row["score"]}, lambda t: bars, [B.MINE])
    t = trade_store.fetch_open("Lab").iloc[0]
    assert (t["strategy"], float(t["price"]), float(t["sl"])) == (B.MINE.strategy, 210.0, 178.5)
    assert trade_store.kv_get(B.MINE.orders_key, [], user_id=common.SCAN_USER) == []


def test_top_picks_and_analyze_offer_both_actions(tmp_path, monkeypatch):
    from lab_app import common
    monkeypatch.setattr(trade_store, "_SQLITE_PATH", str(tmp_path / "trades.db"))
    common.enable_lab_storage()
    _one_pick(common)
    at = AppTest.from_file(os.path.join(_ROOT, "lab_app", "pages", "top_picks.py"), default_timeout=120)
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    labels = [b.label for b in at.button]
    assert "📝 Paper trade this" in labels and "🔍 Analyze" in labels
    at = AppTest.from_file(os.path.join(_ROOT, "lab_app", "pages", "analyze.py"), default_timeout=120)
    at.session_state[common.ANALYZE_KEY] = "AAA.NS"
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    text = " ".join(m.value for m in at.markdown)
    assert "How long to hold" in text and "**When to sell**" in text and "Trend" in text   # parts, hint, Explain
    assert "📝 Paper trade this" in [b.label for b in at.button]


def test_home_sums_up_the_lab_in_one_glance(tmp_path, monkeypatch):
    """Today: main account vs the average stock, open trades, this week's picks, news warnings, books."""
    from analysis.lab import book_stats as bs
    from analysis.lab import books as B
    from lab_app import common
    monkeypatch.setattr(trade_store, "_SQLITE_PATH", str(tmp_path / "trades.db"))
    trade_store.ensure_schema()
    trade_store.kv_set("news_ratings", [{"symbol": "AAA", "date": common.today_ist().isoformat(), "rating": "bad",
                                         "reason": "Promoter selling"}], user_id="_system")
    common.enable_lab_storage()
    monkeypatch.setattr(common, "nifty500", lambda: ["AAA.NS"])
    _one_pick(common)
    trade_store.open_trade("AAA.NS", 190.0, 100, 161.5, None, reason="Auto: x", account=B.MAIN.account,
                           strategy=B.MAIN.strategy, timestamp="2026-12-14T09:15:00")
    trade_store.kv_set(bs.DAILY_KEY, {"2026-12-14": {"books": {"main": 1_000_000.0}, "avg_stock": 100.0},
                                      "2026-12-15": {"books": {"main": 1_010_000.0}, "avg_stock": 100.5}},
                       user_id=common.SCAN_USER)
    at = AppTest.from_file(os.path.join(_ROOT, "lab_app", "pages", "home.py"), default_timeout=120)
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    text = " ".join(m.value for m in at.markdown)
    for part in ("Main account vs the average stock", "Open trades", "Practice books", "This week&#x27;s picks",
                 "News warnings", "Your picks"):
        assert part in text or part.replace("&#x27;", "'") in text, part
    assert "🔴 **AAA** (you hold it): Promoter selling" in text
    assert "📝 Paper trade this" in [b.label for b in at.button]


def test_watchlist_legend_rule_line_and_marks(tmp_path, monkeypatch):
    """Tomorrow's Watchlist: one-line legend, the plain breakout rule, and held / news marks on each card."""
    from analysis.lab import books as B
    from lab_app import common
    monkeypatch.setattr(trade_store, "_SQLITE_PATH", str(tmp_path / "trades.db"))
    trade_store.ensure_schema()
    trade_store.kv_set("news_ratings", [{"symbol": "AAA", "date": common.today_ist().isoformat(), "rating": "good",
                                         "reason": "Order win"}], user_id="_system")
    common.enable_lab_storage()
    row = _one_pick(common)
    common.save_scan({"rows": [dict(row, buckets=[{"bucket": "breakout", "reason": "Closed above its 20-day high"}])]},
                     common.today_ist())
    trade_store.open_trade("AAA.NS", 190.0, 10, 161.5, None, reason="x", account=B.MAIN.account,
                           strategy=B.MAIN.strategy)
    at = AppTest.from_file(os.path.join(_ROOT, "lab_app", "pages", "watchlist.py"), default_timeout=120)
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    caps = " ".join(x.value for x in at.caption)
    assert "How to read this page" in caps and "20-day or 52-week high" in caps
    text = " ".join(m.value for m in at.markdown)
    assert "📒 in the Lab account" in text and "🟢 Order win" in text and "BREAKOUT" in text


def test_watchlist_follows_main_page_structure(tmp_path, monkeypatch):
    """Same order as the main app: strip, Previous picks from the lab ledger, Fresh picks, a Past results tab."""
    import datetime as dt
    from types import SimpleNamespace

    from analysis import verdict_ledger as vl
    from lab_app import common
    monkeypatch.setattr(trade_store, "_SQLITE_PATH", str(tmp_path / "trades.db"))
    trade_store.ensure_schema()
    common.enable_lab_storage()
    _one_pick(common)
    day = vl.session_date() - dt.timedelta(days=3)
    while not vl.is_trading_day(day):   # log_verdict refuses a weekend/holiday backfill date
        day -= dt.timedelta(days=1)
    for t, bucket, sc in (("AAA.NS", "dip", 81), ("BBB.NS", "breakdown", 30), ("CCC.NS", "close", 75)):
        fv = SimpleNamespace(verdict="BUY", conviction=sc, confidence=None, horizon="short", subsystem_labels={},
                             limiting_gate=None, primary_reason=bucket)
        assert vl.log_verdict(ticker=t, final_verdict=fv, entry_price=100.0, composite_score=sc, as_of=day,
                              signal_tags=[f"tw:{bucket}"], source="lab_tomorrow_watchlist", horizon="short")
    at = AppTest.from_file(os.path.join(_ROOT, "lab_app", "pages", "watchlist.py"), default_timeout=120)
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    text = " ".join(m.value for m in at.markdown)
    for part in ("Scanned", "Buy names, 5 days", "Previous picks · follow-through", "Fresh picks · next session",
                 "81/100 · dip in a strong stock", "strong close", "Pending"):
        assert part in text, part
    assert text.index("Previous picks") < text.index("Fresh picks")
    caps = " ".join(x.value for x in at.caption)
    assert f"All 3 picks from {day.isoformat()}: 0 hit · 0 miss · 0 flat · 3 pending" in caps
    assert [t.label for t in at.tabs][-1] == "📊 Past results (1)"
    assert any("breakdown risk" in m.value and "CCC" in m.value for m in at.markdown)   # the Past results table


def test_main_app_reads_lab_kv_read_only(tmp_path, monkeypatch):
    """The main app's Analyze page reads the lab's saved scan without switching to lab storage."""
    monkeypatch.setattr(trade_store, "_SQLITE_PATH", str(tmp_path / "trades.db"))
    assert trade_store.lab_kv_get("lab_scan_latest", "none", user_id="_system") == "none"   # no lab file yet
    from lab_app import common
    main_path = trade_store._SQLITE_PATH
    common.enable_lab_storage()
    trade_store.kv_set("lab_scan_latest", {"date": "2026-12-11", "rows": []}, user_id="_system")
    monkeypatch.setattr(trade_store, "_SQLITE_PATH", main_path)   # back to the main app
    assert trade_store.lab_kv_get("lab_scan_latest", None, user_id="_system")["date"] == "2026-12-11"
    assert trade_store.kv_get("lab_scan_latest", None, user_id="_system") is None   # main data untouched


def test_paper_trades_guide_and_book_picker(tmp_path, monkeypatch):
    """Owner 17 Dec 2026: a plain guide at the top, and every book's trades reachable here."""
    from analysis.lab.books import BOOKS
    from lab_app import common
    monkeypatch.setattr(trade_store, "_SQLITE_PATH", str(tmp_path / "trades.db"))
    common.enable_lab_storage()
    other = next(b for b in BOOKS if b.account != "Lab")
    trade_store.open_trade("ZZZ.NS", 100.0, 10, 85.0, None, reason="Auto: x",
                           account=other.account, strategy=other.strategy)
    at = AppTest.from_file(os.path.join(_ROOT, "lab_app", "pages", "paper_trades.py"), default_timeout=120)
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    guide = " ".join(str(m.value) for m in at.info)
    assert "Experiments" in guide and "📝 Paper trade this" in guide and "Add a trade by hand" in guide
    picker = at.selectbox(key="lab_pt_book")
    assert len(picker.options) == 1 + sum(b.account != "Lab" for b in BOOKS)
    assert not at.dataframe                                   # main account has no trades yet
    picker.select(picker.options[[b.name for b in BOOKS if b.account != "Lab"].index(other.name) + 1]).run()
    assert not at.exception, [e.value for e in at.exception]
    page = " ".join(m.value for m in at.markdown)
    assert "<b>ZZZ</b>" in page and f"**{other.name}**" in page   # the book's own rule, not "Added by hand"


def test_per_stock_one_row_best_first():
    from lab_app import ui
    df = pd.DataFrame([
        {"ticker": "A.NS", "verdict": "BUY", "logged_date": "2026-12-14", "ret_1d": 1.0, "ret_5d": 2.0},
        {"ticker": "A.NS", "verdict": "BUY", "logged_date": "2026-12-15", "ret_1d": 9.0, "ret_5d": None},
        {"ticker": "B.NS", "verdict": "STRONG BUY", "logged_date": "2026-12-14", "ret_1d": 3.0, "ret_5d": 20.0},
        {"ticker": "C.NS", "verdict": "BUY", "logged_date": "2026-12-18", "ret_1d": None, "ret_5d": None},
        {"ticker": "D.NS", "verdict": "AVOID", "logged_date": "2026-12-14", "ret_1d": 50.0, "ret_5d": 50.0},
    ])
    out = ui.per_stock(df)
    assert list(out["ticker"]) == ["B.NS", "A.NS", "C.NS"]
    a = out.set_index("ticker").loc["A.NS"]
    assert (a["times"], a["first"], a["ret_1d"], a["ret_5d"], a["best"]) == (2, "2026-12-14", 1.0, 2.0, 9.0)


def test_sell_rule_and_open_price_in_plain_words():
    from analysis.lab import books as B
    from lab_app import ui
    assert ui.sell_rule(B.MINE) == ("No fixed target: sells when the score falls below 40, the trend turns down, "
                                    "or after 120 trading days.")
    assert ui.sell_rule(B.CONTROL).startswith("Sells at its target price, or when the lab rates it Avoid or Sell")
    assert "you close it" in ui.sell_rule(None)
    trade = {"ticker": "A.NS", "timestamp": "2026-12-18T09:15:00"}
    assert ui.price_now(trade, {"A.NS": 10.0}, "2026-12-18") == 10.0
    assert ui.price_now(trade, {"A.NS": 10.0}, "2026-12-17") is None   # bought after that close


def test_paper_trades_and_calibration_show_the_clear_tables(tmp_path, monkeypatch):
    monkeypatch.setattr(trade_store, "_SQLITE_PATH", str(tmp_path / "trades.db"))
    from lab_app import common
    common.enable_lab_storage()
    trade_store.ensure_schema()
    trade_store.open_trade("AAA.NS", 100.0, 10, 85.0, None, reason="Auto: x", account="Lab",
                           strategy="Lab main: your picks", timestamp="2026-12-14T09:15:00")
    tid = trade_store.open_trade("BBB.NS", 50.0, 10, 40.0, None, reason="Auto: x", account="Lab",
                                 strategy="Lab main: your picks", timestamp="2026-12-14T09:15:00")
    trade_store.close_trade(tid, 55.0, "Score faded to 30/100 (below 40): sold at the close")
    monkeypatch.setattr(common, "saved_scan", lambda: {
        "rows": [{"ticker": "AAA.NS", "price": 110.0}], "error": None, "as_of": "2026-12-18"})
    at = AppTest.from_file(os.path.join(_ROOT, "lab_app", "pages", "paper_trades.py"), default_timeout=120)
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    page = " ".join(m.value for m in at.markdown)
    for part in ("No fixed target: sells when", "₹110.00", "Held for", "Score faded to 30/100"):
        assert part in page, part

    from analysis import verdict_ledger as vl
    monkeypatch.setattr(vl, "_regime_at_log", lambda as_of: None)
    monkeypatch.setattr(vl, "_breadth_shadow", lambda: (None, None))
    fv = types.SimpleNamespace(verdict="BUY", conviction=90, confidence=None, horizon="short",
                               subsystem_labels={}, limiting_gate=None, primary_reason="lab")
    assert vl.log_verdict(ticker="AAA.NS", final_verdict=fv, entry_price=100.0, source=common.LAB_SOURCE,
                          horizon="short")
    at = AppTest.from_file(os.path.join(_ROOT, "lab_app", "pages", "calibration.py"), default_timeout=120)
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    page = " ".join(m.value for m in at.markdown)
    assert "Times picked" in page and "<b>AAA</b>" in page


def test_phone_menu_does_not_cover_the_page():
    """A tapped menu link must not leave the menu over the page on a phone (29 Dec 2026)."""
    import pathlib

    from lab_app import common
    app = pathlib.Path(common.__file__).with_name("app.py").read_text(encoding="utf-8")
    assert 'initial_sidebar_state="auto"' in app
    assert "stSidebarCollapseButton" in common._CLOSE_MENU_ON_PHONE
