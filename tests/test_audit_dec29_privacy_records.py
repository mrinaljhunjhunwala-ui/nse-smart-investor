"""Audit 29 Dec 2026: private lists behind the PIN, holdings that keep their own numbers, alerts that
are retried, and no bot token in the logs. Offline, temp SQLite."""
from __future__ import annotations

import datetime as dt
import socket
import time
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

import trade_store
from utils import portfolios as P

_PAGES = Path(__file__).resolve().parents[1] / "dashboard" / "pages"
_UNLOCK = "_pin_unlocked_at_my_portfolio"


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    def _blocked(*a, **k):
        raise OSError("network blocked")
    monkeypatch.setattr(socket.socket, "connect", _blocked)
    monkeypatch.setattr(socket, "create_connection", _blocked)
    monkeypatch.setattr(trade_store, "_SQLITE_PATH", str(tmp_path / "t.db"))
    monkeypatch.setattr(trade_store, "_database_url", lambda: None)
    monkeypatch.setenv("ANGEL_PAGE_PIN", "4821")
    trade_store.ensure_schema()


def _run(page, unlocked=False):
    at = AppTest.from_file(str(_PAGES / page), default_timeout=180)
    if unlocked:
        at.session_state[_UNLOCK] = time.time()
    at.run()
    assert not at.exception, at.exception
    return at


def _all_text(at):
    out = []
    for kind in ("markdown", "caption", "text", "error", "info"):
        out += [str(e.value) for e in getattr(at, kind)]
    return "\n".join(out + [e.label for e in at.expander])


# ── PIN ──────────────────────────────────────────────────────────────────────

def test_alert_log_needs_the_pin():
    ist = dt.datetime.now(dt.timezone(dt.timedelta(hours=5, minutes=30))).date()
    trade_store.kv_set(f"alerts_sent:{ist}", [{"time": "10:00", "subject": "SECRETSTOCK alert", "text": "SELL SECRETSTOCK"}],
                       user_id="_system")
    assert "SECRETSTOCK" not in _all_text(_run("02_today.py"))
    assert "SECRETSTOCK" in _all_text(_run("02_today.py", unlocked=True))


def _filings_app():
    from dashboard.views import filings
    filings.render()


def test_filings_need_the_pin(monkeypatch):
    import data.filings_log as fl
    reads = []
    monkeypatch.setattr(fl, "load", lambda *a, **k: reads.append(1) or [])
    at = AppTest.from_function(_filings_app, default_timeout=60).run()
    assert not at.exception and reads == []
    at = AppTest.from_function(_filings_app, default_timeout=60)
    at.session_state[_UNLOCK] = time.time()
    at.run()
    assert not at.exception and reads == [1]


def test_paper_trades_page_needs_the_pin():
    at = _run("07_paper_trades.py")
    assert "PIN-protected" in _all_text(at) and not any(b.key == "pt_submit" for b in at.button)
    at = _run("07_paper_trades.py", unlocked=True)
    assert any(b.key == "pt_submit" for b in at.button)


def _popover_app():
    from dashboard.shared.trade_utils import _paper_trade_popover
    _paper_trade_popover("AAA.NS", 100.0, 85.0, 130.0, "x", "k")


def test_paper_trade_button_on_a_pick_needs_the_pin(monkeypatch):
    import dashboard.shared.trade_utils as tu
    monkeypatch.setattr(tu, "_live_quote_price", lambda t: 100.0)
    at = AppTest.from_function(_popover_app, default_timeout=60).run()
    assert not at.exception and not any(b.key == "k_confirm" for b in at.button)
    at = AppTest.from_function(_popover_app, default_timeout=60)
    at.session_state[_UNLOCK] = time.time()
    at.run()
    assert not at.exception and any(b.key == "k_confirm" for b in at.button)


# ── holdings ─────────────────────────────────────────────────────────────────

def _row(t, q, p, d):
    return {"ticker": t, "quantity": float(q), "avg_buy_price": float(p), "date_bought": d}


ROWS = [_row("AAA.NS", 10, 100, "2024-01-01"), _row("BBB.NS", 20, 200, "2024-02-02"), _row("CCC.NS", 30, 300, "")]


@pytest.fixture
def portfolio_page(monkeypatch):
    import analysis.score as S
    monkeypatch.setattr(S, "score_stock", lambda *a, **k: (_ for _ in ()).throw(ConnectionError("x")))
    P.save(P.BROKER, [dict(r) for r in ROWS])
    return lambda: _run("06_my_portfolio.py", unlocked=True)


def test_viewing_does_not_invent_a_purchase_date(portfolio_page):
    portfolio_page()
    assert P.load()[P.BROKER] == ROWS


def test_deleting_a_holding_leaves_the_others_alone(portfolio_page):
    at = portfolio_page()
    next(b for b in at.button if b.label == "🗑️").click().run()
    assert not at.exception, at.exception
    assert P.load()[P.BROKER] == ROWS[1:]


def test_editing_one_holding_saves_only_that_one(portfolio_page):
    at = portfolio_page()
    next(n for n in at.number_input if n.value == 20.0).set_value(25.0).run()
    assert P.load()[P.BROKER] == [ROWS[0], dict(ROWS[1], quantity=25.0), ROWS[2]]


def test_a_list_changed_elsewhere_is_not_reverted_by_an_open_page(portfolio_page):
    at = portfolio_page()
    new = [dict(ROWS[0], quantity=99.0)] + ROWS[1:]
    P.save(P.BROKER, new)                      # the daily broker sync
    at.run()
    assert P.load()[P.BROKER] == new


def _break_reads(monkeypatch):
    real = trade_store._get_conn

    def conn():
        import traceback
        if any(f.name.startswith("kv_get") for f in traceback.extract_stack()):
            raise OSError("db down")
        return real()
    monkeypatch.setattr(trade_store, "_get_conn", conn)


def test_failed_read_never_wipes_the_other_portfolio(monkeypatch):
    P.save("Papa", [ROWS[0]])
    with monkeypatch.context() as m:
        _break_reads(m)
        with pytest.raises(OSError):
            P.save(P.BROKER, [ROWS[1]])
    assert P.load()["Papa"] == [ROWS[0]]


def test_page_with_a_failed_read_offers_no_editing(portfolio_page, monkeypatch):
    with monkeypatch.context() as m:
        _break_reads(m)
        at = portfolio_page()
        assert "could not be read" in _all_text(at)
        assert not any(b.label == "Add holding" for b in at.button)
    assert P.load()[P.BROKER] == ROWS


# ── alerts ───────────────────────────────────────────────────────────────────

@pytest.fixture
def tg(monkeypatch):
    import alerts.check_alerts as ca
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:SECRET")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "1")
    for k in ("ALERT_GMAIL_ADDRESS", "ALERT_GMAIL_APP_PASSWORD", "ALERT_GMAIL_TO", "TELEGRAM_MODEL_BOT_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    return ca


def test_telegram_down_and_no_email_is_not_delivered(tg, monkeypatch):
    monkeypatch.setattr(tg, "_tg_post", lambda *a: False)
    assert tg.dispatch("hello") is False


def test_nothing_configured_still_counts_as_local_delivery(tg, monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN")
    assert tg.dispatch("hello") is True


def test_long_message_goes_out_in_parts_telegram_accepts(tg, monkeypatch):
    sent = []
    monkeypatch.setattr(tg, "_tg_post", lambda tok, chat, text: sent.append(text) or True)
    text = "\n\n".join(f"<b>STOCK{i}</b> " + "x" * 200 for i in range(40))
    assert tg.send_telegram(text)
    assert len(sent) > 1 and all(len(s) <= 4096 for s in sent)
    assert "\n\n".join(sent) == text


def test_bot_token_never_printed(monkeypatch, capsys):
    import requests

    import utils.telegram as t

    def boom(url, **k):
        raise requests.ConnectionError(f"Max retries exceeded with url: {url}")
    monkeypatch.setattr(t.requests, "post", boom)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:SECRET")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "1")
    assert t.TelegramAlerter().send_text("x") is False
    assert "SECRET" not in capsys.readouterr().out
