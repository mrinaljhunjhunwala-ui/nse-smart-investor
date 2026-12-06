"""Offline tests: filings for holdings/watchlist reach Telegram once; corp-info cache expires."""
from __future__ import annotations

import datetime as dt
import sys
import types

import alerts.catalyst_alerts as CA
import alerts.check_alerts as ca
import alerts.filings_alerts as FA
import data.nse_announcements as N
import data.nse_corp_info as NC

IST = N.IST
NOW = dt.datetime(2026, 12, 7, 10, 30, tzinfo=IST)


def _filing(sym, cat, when, detail=""):
    return {"symbol": sym, "when": when, "category": cat, "headline": cat, "detail": detail, "url": "https://x/y.pdf"}


def _setup(monkeypatch, filings):
    kv = {"manual_portfolio_holdings": [{"ticker": "IDFCFIRSTB.NS"}], "my_watchlist_rows": [{"ticker": "COFORGE"}],
          "watchlist": ["YATRA"]}
    mod = types.ModuleType("trade_store")
    mod.kv_get = lambda key, default=None, **k: kv.get(key, default)
    monkeypatch.setitem(sys.modules, "trade_store", mod)
    sent = []
    monkeypatch.setattr(ca, "dispatch", lambda msg, subject="": sent.append(msg) or True)
    monkeypatch.setattr(ca, "_FORCE_SEND", False)
    monkeypatch.setattr(CA, "_holidays", lambda: frozenset())
    monkeypatch.setattr(N, "fetch_announcements", lambda since, until=None: filings)
    return sent


def test_board_outcome_for_holding_is_sent_once(monkeypatch):
    # The real 4 Dec 2026 IDFC First Bank filing: text never says "results" or "dividend".
    f = [_filing("IDFCFIRSTB", "Outcome of Board Meeting", NOW - dt.timedelta(minutes=40),
                 "IDFC First Bank Limited has informed the Exchange regarding Outcome of Board Meeting held on December 04, 2026."),
         _filing("COFORGE", "Shareholders meeting", NOW - dt.timedelta(minutes=30)),
         _filing("RANDOMCO", "Outcome of Board Meeting", NOW - dt.timedelta(minutes=20))]
    sent = _setup(monkeypatch, f)
    state: dict = {}
    assert FA.check_filings(state, "2026-12-07", NOW) == 1
    assert "IDFCFIRSTB" in sent[0] and "COFORGE" in sent[0] and "RANDOMCO" not in sent[0]
    assert "inside the PDF" in sent[0]
    assert FA.check_filings(state, "2026-12-07", NOW) == 0      # same filings are not sent again
    assert len(sent) == 1


def test_no_filings_sends_nothing(monkeypatch):
    sent = _setup(monkeypatch, [])
    assert FA.check_filings({}, "2026-12-07", NOW) == 0 and not sent


def test_corp_info_cache_expires(monkeypatch):
    calls = []

    class R:
        status_code = 200
        text = "{}"
        def json(self):
            return {"latest_announcements": {"data": [{"n": len(calls)}]}}

    class S:
        def get(self, url, timeout=0):
            calls.append(url)
            return R()

    monkeypatch.setattr(NC, "_ensure_session", lambda: S())
    NC._cache.clear()
    NC.get_corp_info("ZZTEST")
    n = len(calls)
    NC.get_corp_info("ZZTEST")
    assert len(calls) == n                                       # fresh entry is reused
    NC._cache["ZZTEST"]["ts"] -= NC._CACHE_TTL_S + 1
    NC.get_corp_info("ZZTEST")
    assert len(calls) > n                                        # an old entry is fetched again
    NC._cache.clear()


def test_filings_are_saved_and_pdf_facts_read(monkeypatch):
    import alerts.filings_enrich as FE
    from analysis.filing_facts import extract_facts
    from data import filings_log as FL
    f = [_filing("IDFCFIRSTB", "Outcome of Board Meeting", NOW - dt.timedelta(minutes=40))]
    _setup(monkeypatch, f)
    kv = {}
    mod = sys.modules["trade_store"]
    mod.kv_set = lambda key, value, user_id="default", **k: kv.__setitem__(key, value) or True
    held = {"manual_portfolio_holdings": [{"ticker": "IDFCFIRSTB"}]}
    mod.kv_get = lambda key, default=None, user_id="default", **k: kv.get(key) or held.get(key, default)
    assert FA.check_filings({}, "2026-12-07", NOW) == 1
    rows = FL.load()
    assert len(rows) == 1 and rows[0]["symbol"] == "IDFCFIRSTB" and not rows[0]["enriched"]
    text = ("The Board approved the unaudited financial results. Interim dividend of Rs. 2.50 per equity "
            "share; record date 12 December 2026.")
    assert FE.enrich(rows, read=lambda u: text, explain=lambda t: "Pays a dividend.") == 1
    assert rows[0]["summary"] == "Pays a dividend." and rows[0]["enriched"]
    assert "Interim dividend ₹2.50 per share" in rows[0]["facts"]
    assert "Financial results approved" in extract_facts(text)
    assert FE.enrich(rows, read=lambda u: 1 / 0) == 0           # already read: not fetched again
