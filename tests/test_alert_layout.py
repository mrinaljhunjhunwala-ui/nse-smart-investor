"""Alert layout (alerts/layout.py) and the Lab's Tomorrow's Watchlist message (owner, 28 Dec 2026)."""
import datetime as dt

import pytest

import alerts.check_alerts as ca
from alerts import lab_watchlist as lw
from alerts.layout import roomy

DAY = dt.date(2026, 12, 28)


def test_each_stock_is_its_own_block_with_one_detail_per_line():
    msg = ("🌙 <b>Tomorrow's Watchlist</b> · scan at 15:52 IST\n🚀 <b>Breakouts</b>\n"
           "BUY  <b>M&amp;M</b>  above ₹100.00 · stop ₹85.00 (15% below) · score 80/90\n"
           "WATCH  <b>BBB</b>  under the buy bar · score 70/90\n<i>Model output, not a guarantee.</i>")
    assert roomy(msg).split("\n\n") == [
        "🌙 <b>Tomorrow's Watchlist</b> · scan at 15:52 IST", "🚀 <b>Breakouts</b>",
        "🟢 BUY  <b>M&amp;M</b>  above ₹100.00\n• Stop ₹85.00 (15% below)\n• Score 80/90",
        "🟡 WATCH  <b>BBB</b>  under the buy bar\n• Score 70/90", "<i>Model output, not a guarantee.</i>"]


def test_indented_details_stay_with_their_stock_and_long_reasons_move_under_the_name():
    out = roomy("T\nBUY  <b>AAA</b>  ₹100.00\n   score 80/90 · don't buy above ₹102.00\n"
                "⚠️ <b>BBB</b>  is halfway to its stop: ₹560.00 (-4.1%), stop ₹537.00. Check it.")
    assert "🟢 BUY  <b>AAA</b>  ₹100.00\n• Score 80/90\n• Don't buy above ₹102.00\n\n⚠️ <b>BBB</b>\n• Is halfway" in out


@pytest.mark.parametrize("msg", ["", "one line", "HOLD  <b>A</b>, <b>B</b>", "T\nHOLD  <b>A</b>, <b>B</b>",
                                 "T\n⭐ <b>Top Picks</b> · 20 names\nVs the Nifty: <b>+1.0 pts</b> · 12 of 20 ahead"])
def test_other_lines_keep_their_words(msg):
    assert roomy(msg).replace("\n", "") == msg.replace("\n", "")


def test_dispatch_lays_out_every_alert(monkeypatch):
    sent = []
    monkeypatch.setattr(ca, "send_telegram", lambda m, model=False: sent.append(m) or True)
    monkeypatch.setattr(ca, "send_gmail", lambda s, m: sent.append(m) or True)
    monkeypatch.setattr(ca, "_log_sent", lambda s, m: sent.append(m))
    assert ca.dispatch("T\nSELL  <b>ONGC</b>  +0.5% · below its average")
    assert sent == ["T\n\n🔴 SELL  <b>ONGC</b>  +0.5%\n• Below its average"] * 3


def _row(t, bucket, total, action="BUY"):
    return {"ticker": f"{t}.NS", "price": 100.0, "score": {"total": total, "action": action},
            "buckets": [{"bucket": bucket, "rsi2": 5.0}]}


def test_lab_list_has_a_stop_on_every_buy_and_says_it_is_unproven():
    from tests.test_alert_copy_no_advice import _assert_descriptive
    rows = [_row("DIP", "dip", 88), _row("WEAKDIP", "dip", 60), _row("DOWN", "breakdown", 20, "SELL"),
            _row("HELDOFF", "breakout", 72, "WATCH")] + [_row(f"B{i}", "breakout", 95 - i) for i in range(10)]
    lines = lw.watchlist_lines(rows, DAY, {"sessions": 6, "net_vs_avg": 0.58})
    msg = "\n".join(lines)
    _assert_descriptive(msg)
    assert "LAB" in lines[0] and "unproven" in lines[1] and "6 days" in lines[1] and "0.6% ahead of" in lines[1]
    assert "BUY  <b>DIP</b>  ₹100.00 · stop ₹85.00 (15% below) · Lab score 88/100" in msg
    assert "WEAKDIP" not in msg and "DOWN" not in msg          # under 70 / a warning, not a buy
    assert "<b>B2</b>" in msg and "Also: B3, B4, B5, B6, B7 and 3 more in the Lab app" in msg
    assert lw.watchlist_lines([_row("DOWN", "breakdown", 20, "SELL")], DAY) == []
    assert "stop ₹" not in "\n".join(lw.watchlist_lines([_row("W", "breakout", 72, "WATCH")], DAY))


@pytest.mark.parametrize("rec, words", [(None, "no results"), ({"sessions": 0}, "no results"),
                                        ({"sessions": 1, "net_vs_avg": -0.4}, "1 day of lists so far, 0.4% behind"),
                                        ({"sessions": 9, "net_vs_avg": 0.01}, "level with the average stock")])
def test_lab_record_line(rec, words):
    assert words in lw.record_line(rec)


def test_lab_list_is_sent_once_and_only_for_today(monkeypatch):
    import trade_store
    kv, sent = {}, []
    monkeypatch.setattr(trade_store, "kv_get", lambda k, d=None, user_id=None: kv.get(k, d))
    monkeypatch.setattr(trade_store, "kv_set", lambda k, v, user_id=None: kv.update({k: v}) or True)
    monkeypatch.setattr(ca, "dispatch", lambda m, **k: sent.append(m) or True)
    monkeypatch.setattr(lw, "_record", lambda: None)
    today, rows = dt.datetime.now(ca._IST).date(), [_row("A", "breakout", 90)]
    assert lw.send(rows, today - dt.timedelta(days=1)) == 0 and not sent
    assert lw.send(rows, today) == 1 and lw.send(rows, today) == 0 and len(sent) == 1
