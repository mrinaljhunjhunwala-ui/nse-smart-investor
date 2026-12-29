"""Command Centre's "What needs you" box, the Main vs Lab box and the portfolio undo."""
from utils import cc_actions, portfolios


def test_buys_leave_out_watch_names():
    picks = {"buys": [{"ticker": "A.NS", "entry": 100}, {"ticker": "B.NS", "entry": 100, "tier": "watch"},
                      {"ticker": "C.NS", "entry": 100, "not_buy_reason": "score 70"}]}
    assert [b["symbol"] for b in cc_actions.buys(picks)] == ["A"]


def test_sell_and_check_follow_the_saved_stop_and_score():
    rows = [{"ticker": "STOP", "sl": 90, "side": "BUY"}, {"ticker": "NEAR.NS", "sl": 90, "side": "BUY"},
            {"ticker": "WEAK", "sl": 50, "side": "BUY"}, {"ticker": "FINE", "sl": 50, "side": "BUY"}]
    quotes = {"STOP.NS": {"price": 89}, "NEAR.NS": {"price": 92}, "WEAK.NS": {"price": 100},
              "FINE.NS": {"price": 100}}
    picks = {"sells": [{"ticker": "WEAK.NS", "score": 22}, {"ticker": "FINE.NS", "score": 44}]}
    sell, check = cc_actions.holdings_actions(picks, rows, quotes)
    assert [s for s, _ in sell] == ["STOP", "WEAK"]
    assert [s for s, _ in check] == ["NEAR"]


def test_main_vs_lab_box_says_ahead_or_behind():
    assert "next 7 pm report" in cc_actions.main_vs_lab_html(None)
    html = cc_actions.main_vs_lab_html({"apps": {"Main": {"vs_avg": -0.4, "n": 40},
                                                "Lab": {"vs_avg": 0.25, "n": 12}}, "too_early": True})
    assert "₹0.40 behind" in html and "₹0.25 ahead" in html and "Too early" in html


def test_summary_takes_charges_off():
    from tools.main_vs_lab import summary
    five = {"vs_avg": 0.5, "n_ew": 40, "sessions": 12}
    out = summary({"start": "2026-12-01", "buy": {"Main": {5: five}, "Lab": {5: dict(five, vs_avg=None)}}},
                  "2026-12-29")
    assert out["apps"]["Main"]["vs_avg"] == 0.2 and out["apps"]["Lab"]["vs_avg"] is None
    assert not out["too_early"]


def test_undo_brings_back_a_deleted_stock(tmp_path, monkeypatch):
    import trade_store
    saved: dict = {}
    monkeypatch.setattr(trade_store, "kv_set", lambda k, v, *a, **kw: saved.__setitem__(k, v) or True)
    monkeypatch.setattr(trade_store, "kv_get_strict",
                        lambda k, default=None, *a, **kw: saved.get(k, default), raising=False)
    old = [{"ticker": "A.NS", "quantity": 5.0, "avg_buy_price": 10.0, "date_bought": ""}]
    portfolios.save("Papa", old)
    portfolios.remember("Papa", old, "2026-12-29T10:00:00+05:30")
    portfolios.save("Papa", [])
    assert portfolios.undo_preview([], old) == "bring back A"
    assert portfolios.undo("Papa")
    assert saved[portfolios.KEY]["Papa"] == old
    assert portfolios.last_undo("Papa") is None
