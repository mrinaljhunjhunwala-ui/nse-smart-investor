"""Calibration page "Last 5 trading days" table (owner, 2026-12-13)."""
import pandas as pd
import pytest

from analysis import verdict_ledger as VL


def _ledger():
    r = lambda d, t, v, p, src="shadow_auto", at="10": {   # noqa: E731
        "logged_date": d, "logged_at": f"{d}T{at}:00:00", "ticker": t, "verdict": v,
        "entry_price": p, "source": src}
    return pd.DataFrame([
        r("2026-12-10", "A.NS", "BUY", 100), r("2026-12-10", "A.NS", "STRONG BUY", 999, at="11"),  # dup
        r("2026-12-10", "B.NS", "STRONG BUY", 100),
        r("2026-12-10", "C.NS", "WATCH", 100), r("2026-12-10", "D.NS", "AVOID", 100),
        r("2026-12-10", "E.NS", "BUY", 100, src="momentum_leaders"),   # paused list
        r("2026-12-11", "B.NS", "BUY", 105),
    ])


def _closes():
    # 60 universe names flat at 100 then +2% on the 11th; A +10%, B +5% on the 11th
    rows = [{"symbol": f"U{i}", "date": d, "close": c}
            for i in range(60) for d, c in (("2026-12-10", 100), ("2026-12-11", 102))]
    rows += [{"symbol": "A", "date": "2026-12-11", "close": 110},
             {"symbol": "B", "date": "2026-12-11", "close": 105}]
    return pd.DataFrame(rows)


def test_table_dedupes_drops_non_buys_and_nets_charges():
    t = VL.last_days_buy_table(_ledger(), _closes(), cost_pct=0.25)
    assert list(t["Date"]) == ["2026-12-11", "2026-12-10"]          # newest first
    day = t.set_index("Date").loc["2026-12-10"]
    assert day["BUY calls"] == 2                                     # A once, B; no WATCH/AVOID/paused
    assert day["Up since call"] == "2 of 2"
    assert day["Avg % after charges"] == pytest.approx((10 + 5) / 2 - 0.25)
    assert day["Average stock %"] == pytest.approx(2.0, abs=0.01)
    assert day["Best"] == "A +9.8%" and day["Worst"] == "B +4.8%"
    assert t.set_index("Date").loc["2026-12-11", "Up since call"] == "0 of 1"


def test_table_without_prices_still_lists_days():
    t = VL.last_days_buy_table(_ledger(), pd.DataFrame(columns=["symbol", "date", "close"]))
    assert len(t) == 2 and (t["Up since call"] == "—").all()
    assert VL.last_days_buy_table(pd.DataFrame(), _closes()).empty
