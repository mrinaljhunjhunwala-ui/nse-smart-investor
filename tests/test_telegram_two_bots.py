"""Two Telegram bots: "Market & calls" (main) and "Model report" (TELEGRAM_MODEL_*)."""
import io

import pytest

import alerts.check_alerts as ca
import utils.telegram as tg


@pytest.fixture
def sent(monkeypatch):
    """Stub both network paths; list of bot tokens used. A token in `.down` fails."""
    log = type("Sent", (list,), {"down": set()})()

    def _token(url):
        log.append(url.split("/bot")[1].split("/")[0])
        return log[-1]

    class _Resp(io.BytesIO):
        status = 200

    def urlopen(req, timeout=None):
        if _token(req.full_url) in log.down:
            raise OSError("down")
        return _Resp()

    def post(url, json=None, timeout=None):
        bad = _token(url) in log.down
        return type("R", (), {"status_code": 403 if bad else 200, "text": ""})()

    monkeypatch.setattr(ca.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(tg.requests, "post", post)
    monkeypatch.setattr(ca, "send_gmail", lambda *a: False)
    monkeypatch.setattr(ca, "_log_sent", lambda *a: None)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "main")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "1")
    monkeypatch.setenv("TELEGRAM_MODEL_BOT_TOKEN", "model")
    monkeypatch.setenv("TELEGRAM_MODEL_CHAT_ID", "2")
    return log


def test_market_messages_use_main_bot(sent):
    assert ca.dispatch("BUY  <b>X</b>")          # calls, watchlist, holding alerts
    assert tg.TelegramAlerter().send_signal("X.NS", "BUY", 100.0, sl=92.0)   # paper trader
    assert sent == ["main", "main"]


def test_model_messages_use_model_bot(sent):
    import scripts.price_relay as relay
    import scripts.provider_canary as canary
    import scripts.warm_price_store as store
    import tools.refresh_universe as universe

    assert ca.dispatch("report card", model=True)
    assert relay.telegram_notify("relay stopped")
    assert canary.send_telegram("canary")
    store._telegram("price_store: ok")
    universe.notify("Universe check: unchanged")
    assert sent == ["model"] * 5


@pytest.mark.parametrize("unset", ["TELEGRAM_MODEL_BOT_TOKEN", "TELEGRAM_MODEL_CHAT_ID"])
def test_no_second_bot_falls_back_to_main(sent, monkeypatch, unset):
    monkeypatch.setenv(unset, "")   # an unset GitHub secret arrives as ""
    assert ca.send_telegram("x", model=True)
    assert tg.TelegramAlerter(model=True).send_text("x")
    assert sent == ["main", "main"]


def test_broken_second_bot_falls_back_to_main(sent):
    sent.down.add("model")
    assert ca.send_telegram("x", model=True)
    assert tg.TelegramAlerter(model=True).send_text("x")
    assert sent == ["model", "main", "model", "main"]
