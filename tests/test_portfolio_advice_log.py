"""My Portfolio's add / trim / sell advice is logged once per change, then graded."""
from analysis import app_scorecard as sc
from analysis.portfolio_posture import HoldingPosture, record_advice


def _h(symbol, posture, ltp=100.0):
    return HoldingPosture(symbol=symbol, qty=1, avg_price=90.0, ltp=ltp, pnl_pct=0.0, posture=posture,
                          reason="", filters_passing=3)


def test_advice_is_logged_only_when_it_changes():
    log = record_advice(None, [_h("A", "ADD_WATCH"), _h("B", "HOLD"), _h("C", "EXIT_WATCH")], "2026-12-28")
    log = record_advice(log, [_h("A", "ADD_WATCH"), _h("B", "TRIM_WATCH", 95.0)], "2026-12-29")
    log = record_advice(log, [_h("A", "HOLD")], "2026-12-30")
    log = record_advice(log, [_h("A", "ADD_WATCH")], "2026-12-31")
    got = [(e["date"], e["symbol"], e["advice"]) for e in log["entries"]]
    assert got == [("2026-12-28", "A", "ADD"), ("2026-12-28", "C", "SELL"), ("2026-12-29", "B", "TRIM"),
                   ("2026-12-31", "A", "ADD")]


def test_sell_advice_beats_when_the_stock_then_lags():
    log = {"entries": [{"advice": "SELL", "ret_5": -4.0, "avg_5": 1.0},
                       {"advice": "ADD", "ret_5": 3.0, "avg_5": 1.0}]}
    add, sell = sc.advice_rows(log)
    assert (add["source"], add["w1"]["diff"]) == ("Portfolio advice · add", 2.0)
    assert sell["source"] == "Portfolio advice · trim or sell"
    assert (sell["w1"]["diff"], sell["w1"]["win_pct"]) == (5.0, 100.0)
    assert sc.advice_rows(None)[0]["w1"]["n"] == 0
