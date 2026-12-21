"""Re-buy watch: stop-outs are watched, a recovery sends one message, signals are graded."""
from types import SimpleNamespace

import numpy as np
import pandas as pd

from trading import rebuy_watch as RW


class _Store:
    def __init__(self, trades):
        self.kv, self.trades = {}, pd.DataFrame(trades)

    def list_accounts(self):
        return ["My Account"]

    def load_by_account(self, a):
        return self.trades

    def kv_get(self, k, d=None):
        return self.kv.get(k, d)

    def kv_set(self, k, v):
        self.kv[k] = v
        return True


def _trade(tid, tk, price, exit_price, day, reason="Stop-loss hit (alerts job)"):
    return {"id": tid, "ticker": tk, "action": "BUY", "status": "CLOSED", "price": price,
            "exit_price": exit_price, "exit_time": f"{day}T11:00:00", "exit_reason": reason}


def _bars(closes, end="2026-12-31"):
    idx = pd.bdate_range(end=end, periods=len(closes))
    c = pd.Series(closes, index=idx, dtype=float)
    return pd.DataFrame({"Open": c, "High": c, "Low": c, "Close": c})


# 150 rising days, a slide to a low after the stop, then a rebound well above the low.
_UP = list(np.linspace(800, 1150, 150))
_RAY = _bars(_UP + [1100, 1048.8, 1010, 1000, 1020, 1060, 1090, 1100, 1110, 1120])
_STOP_DAY = _RAY.index[151].strftime("%Y-%m-%d")


def test_only_stop_exits_are_watched():
    assert RW.is_stop_exit("Gapped below stop — filled at open (daily-bar catch-up)")
    assert not RW.is_stop_exit("Target hit (alerts job)")
    s = _Store([_trade(1, "RAYMOND.NS", 1220, 1048.8, "2026-12-17"),
                _trade(2, "TCS.NS", 3000, 3300, "2026-12-17", "Target hit")])
    assert list(RW.sync_watch(s, "2026-12-21")) == ["RAYMOND.NS"]


def test_real_fill_beats_corrected_exit():
    r = _trade(1, "RAYMOND.NS", 1220, 1122.4, "2026-12-17",
               "Stop-loss hit (alerts job); booked at -8%, actual fill was ₹1,048.80")
    assert RW.real_exit(r) == 1048.8
    assert RW.sync_watch(_Store([r]), "2026-12-21")["RAYMOND.NS"]["low"] == 1048.8


def test_recovery_records_one_plain_signal_and_logs_it():
    s = _Store([_trade(1, "RAYMOND.NS", 1220, 1048.8, _STOP_DAY)])
    cs = SimpleNamespace(score=62.0, lab_stage=2, action="HOLD")
    run = lambda: RW.run(  # noqa: E731
        s, "2026-12-31", bars_fn=lambda tk: _RAY, score_fn=lambda tk: cs,
                         news_fn=lambda tk: ["Raymond Q3 results"], nifty_fn=lambda d: -1.5)
    assert run() == 1
    msg = s.kv[RW.WATCH_KEY]["RAYMOND.NS"]["why"]
    assert "<b>" not in msg
    assert "RAYMOND" in msg and "₹1,000.00" in msg and "market-wide" in msg and "Raymond Q3" in msg
    assert "WAIT" in msg and "under the 75 buy bar" in msg          # score 62: not a buy yet
    assert run() == 0                                                # once per stock
    w = s.kv[RW.WATCH_KEY]["RAYMOND.NS"]
    assert w["low"] == 1000 and w["now"] == 1120 and w["alerted"]
    assert s.kv[RW.LEDGER_KEY][0]["word"] == "WAIT"


def test_no_message_before_8pct_off_low():
    flat = _bars([x / 12 for x in _UP] + [92, 89.37, 88, 89, 89.8])   # only +2% off the 88 low
    s = _Store([_trade(1, "MAHABANK.NS", 100, 89.37, flat.index[151].strftime("%Y-%m-%d"))])
    assert RW.run(s, "2026-12-31", bars_fn=lambda tk: flat,
                  score_fn=lambda tk: SimpleNamespace(score=80, lab_stage=2, action="BUY")) == 0


def test_ledger_graded_after_charges_vs_average_stock():
    bars = _bars([100.0] * 5 + [110.0] * 25)
    ledger = [{"ticker": "X.NS", "date": bars.index[0].strftime("%Y-%m-%d")}]
    RW.grade_ledger(ledger, lambda tk: bars, lambda d0, d1: 1.0)
    assert ledger[0]["r5"] == round(10 - RW.ROUND_TRIP_COST_PCT, 2) and ledger[0]["avg20"] == 1.0
