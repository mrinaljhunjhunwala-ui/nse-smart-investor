"""Price backups and failure warnings (owner, 29 Dec 2026). No network."""
from __future__ import annotations

import datetime as dt
import json

import pytest

import alerts.check_alerts as ca
from data import nse_mcp, upstox_fetcher
from utils import live_price as lp

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
NOW = dt.datetime(2026, 12, 29, 11, 0, tzinfo=IST)


def test_old_and_end_of_day_quotes_cannot_close_a_trade():
    assert lp.recent_enough({"price": 1, "as_of": "2026-12-29T10:57:00+05:30"}, now=NOW)
    assert lp.recent_enough({"price": 1}, now=NOW)                      # no time carried
    assert not lp.recent_enough({"price": 1, "as_of": "2026-12-29T10:45:00+05:30"}, now=NOW)
    assert not lp.recent_enough({"price": 1, "eod": True}, now=NOW)
    assert not lp.recent_enough({"price": 1, "as_of": "garbled"}, now=NOW)
    assert not lp.recent_enough(None, now=NOW)


def test_nse_quote_is_read_and_needs_a_time():
    stock = {"lastTradedPrice": 110, "preClosePrice": 100, "highPrice": 111, "lowPrice": 99,
             "volume": 5, "latestTimestamp": "2026-12-29 10:58:00"}
    q = nse_mcp.parse_quote({"stock": stock}, now=NOW)
    assert (q["price"], q["high"], q["low"], q["source"]) == (110.0, 111.0, 99.0, "nse")
    assert q["chg_pct"] == pytest.approx(10.0) and q["as_of"] == "2026-12-29T10:58:00+05:30"
    assert nse_mcp.parse_quote({"stock": {"lastTradedPrice": 110}}, now=NOW) is None


def test_nse_comes_before_yahoo(monkeypatch):
    monkeypatch.setattr(lp, "_upstox_quotes", lambda s: {})
    monkeypatch.setattr(lp, "relay_quotes", lambda s: {})
    monkeypatch.setattr("data.angel_fetcher.is_configured", lambda: False)
    monkeypatch.setattr(nse_mcp, "get_batch_quotes", lambda s, max_wait_s=60: {"A.NS": {"price": 5.0}})
    monkeypatch.setattr(nse_mcp, "get_quote", lambda s: {"price": 5.0})
    monkeypatch.setattr(lp, "_yahoo_json_quote", lambda s: pytest.fail("Yahoo asked first"))
    assert lp.get_live_prices_batch(["A.NS"]) == {"A.NS": {"price": 5.0}}
    assert lp.get_live_quote("A.NS") == {"price": 5.0}


def test_nse_stops_asking_after_repeated_failures(monkeypatch):
    monkeypatch.delenv("NSE_MCP_DISABLED")
    calls = []

    def boom(*a, **k):
        calls.append(1)
        raise OSError("down")
    monkeypatch.setattr(nse_mcp.requests, "post", boom)
    nse_mcp.reset()
    try:
        for _ in range(10):
            assert nse_mcp.get_quote("A.NS") is None
        assert len(calls) == 3
    finally:
        nse_mcp.reset()


def test_upstox_warning_needs_two_misses_and_is_sent_once(monkeypatch):
    sent = []
    monkeypatch.setattr(ca, "send_telegram", lambda m, **k: sent.append(m) or True)
    monkeypatch.setattr(upstox_fetcher, "is_configured", lambda: True)
    monkeypatch.setattr(upstox_fetcher, "_token", lambda: "not-a-jwt")
    monkeypatch.setattr(upstox_fetcher, "get_batch_quotes", lambda s: {})
    state: dict = {}
    for _ in range(4):
        ca.check_upstox(state, "2026-12-29", market_open=True)
    assert len(sent) == 1 and "Upstox live prices stopped" in sent[0] and "Yahoo" in sent[0]


def test_upstox_key_expiry_is_warned(monkeypatch):
    import base64
    exp = int(dt.datetime(2027, 1, 5, 12, tzinfo=IST).timestamp())
    token = "x." + base64.urlsafe_b64encode(json.dumps({"exp": exp}).encode()).decode().rstrip("=") + ".y"
    sent = []
    monkeypatch.setattr(ca, "send_telegram", lambda m, **k: sent.append(m) or True)
    monkeypatch.setattr(upstox_fetcher, "is_configured", lambda: True)
    monkeypatch.setattr(upstox_fetcher, "_token", lambda: token)
    monkeypatch.setattr(upstox_fetcher, "get_batch_quotes", lambda s: {"RELIANCE.NS": {"price": 1}})
    ca.check_upstox({}, "2026-12-29", market_open=True)
    assert len(sent) == 1 and "05 Jan 2027" in sent[0]


def test_all_filing_sources_down_is_said_not_silent(monkeypatch):
    from alerts import filings_alerts as fa
    from data import nse_announcements as na

    def boom(*a, **k):
        raise OSError("down")
    for name in ("_nse_announcements", "_rss_announcements", "_bse_announcements"):
        monkeypatch.setattr(na, name, boom)
    na.clear_cache()
    na._breaker.clear()
    monkeypatch.setattr(na, "_all_failed", False)   # restored afterwards
    sent = []
    monkeypatch.setattr(ca, "dispatch", lambda m, **k: sent.append(m) or True)
    monkeypatch.setattr(fa, "my_symbols", lambda: {"TCS"})
    state: dict = {}
    assert fa.check_filings(state, "2026-12-29", now=NOW) == 1
    assert fa.check_filings(state, "2026-12-29", now=NOW) == 0
    assert len(sent) == 1 and "Couldn't check filings" in sent[0]
    na._breaker.clear()


def test_large_batches_ask_by_first_letter(monkeypatch):
    monkeypatch.delenv("NSE_MCP_DISABLED")
    nse_mcp.reset()
    letters, singles = [], []

    def letter(c, now=None):
        letters.append(c)
        return {f"{c}{i}": {"price": 1.0} for i in range(20)}
    monkeypatch.setattr(nse_mcp, "_letter", letter)
    monkeypatch.setattr(nse_mcp, "get_quote", lambda s: singles.append(s) or {"price": 2.0})
    syms = [f"A{i}.NS" for i in range(20)] + [f"B{i}.NS" for i in range(20)] + ["CSME.NS"]
    out = nse_mcp.get_batch_quotes(syms)
    assert sorted(letters) == ["A", "B", "C"] and singles == ["CSME.NS"] and len(out) == 41
