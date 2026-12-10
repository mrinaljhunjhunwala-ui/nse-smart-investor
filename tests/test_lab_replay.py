"""Offline tests for research/lab_replay.py: summary math, forward returns, no look-ahead."""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from research import lab_replay as lr

N = 420
IDX = pd.bdate_range("2020-01-01", periods=N)


def _frame(seed: int) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    c = 100 * np.exp(np.cumsum(rng.normal(0.0005, 0.01, N)))
    return pd.DataFrame({"Open": c, "High": c * 1.01, "Low": c * 0.99, "Close": c,
                         "Volume": 1000.0}, index=IDX)


def _prices():
    return {"AAA.NS": _frame(1), "BBB.NS": _frame(2), "CCC.NS": _frame(3)}, _frame(9)


SECT = {"AAA.NS": "X", "BBB.NS": "X", "CCC.NS": "Y"}


def _hooks(seen: list) -> lr.Hooks:
    """Fake scorers: score = 20d momentum of the slice, so they depend on the data seen."""
    def new(df, rs, srs):
        seen.append(df.index[-1])
        mom = df["Close"].iloc[-1] / df["Close"].iloc[-21] - 1
        return {"total": 50 + 100 * mom, "action": "BUY" if mom > 0 else "AVOID", "stage": "s"}

    def old(df, tk, sec):
        seen.append(df.index[-1])
        return float(df["Close"].iloc[-1]), "HOLD"

    from analysis.lab import sector_rs
    return lr.Hooks(enrich=lambda df, b: df, old=old, new=new,
                    rs=lambda closes: {k: float(len(s)) % 100 for k, s in closes.items()},
                    classify=lambda df, sc: [{"bucket": "breakout", "reason": "x"}] if sc["total"] > 50 else [],
                    sector_rs=lambda closes, sec: sector_rs(closes, sec, min_members=2))


def _run(prices, bench, tmp_path, hooks, **kw):
    return lr.run_replay(prices, bench, SECT, "2020-12-01", "2021-12-31", 5, str(tmp_path), hooks, **kw)


def test_forward_returns_and_excess(tmp_path):
    prices, bench = _prices()
    df = _run(prices, bench, tmp_path, _hooks([]))
    r = df.iloc[0]
    d = pd.Timestamp(r["date"])
    j = IDX.get_loc(d)
    c = prices[r["ticker"]]["Close"]
    assert r["fwd_5d"] == pytest.approx((c.iloc[j + 5] / c.iloc[j] - 1) * 100)
    b = bench["Close"]
    assert r["ex_5d"] == pytest.approx(r["fwd_5d"] - (b.iloc[j + 5] / b.iloc[j] - 1) * 100)
    # equal-weight excess: mean across the 3 tickers of (fwd - ew) is zero
    same = df[df["date"] == r["date"]]
    assert same["exew_5d"].mean() == pytest.approx(0.0, abs=1e-9)


def test_no_lookahead_scorers_see_only_data_up_to_t(tmp_path):
    prices, bench = _prices()
    seen: list = []
    df = _run(prices, bench, tmp_path / "a", _hooks(seen))
    assert set(pd.to_datetime(df["date"])) == set(seen)  # every call ended exactly on a rebalance date

    # corrupt everything after the cut: scores on/before the cut must not change
    cut = pd.Timestamp("2021-06-01")
    p2 = {k: v.copy() for k, v in prices.items()}
    for v in p2.values():
        v.loc[v.index > cut, ["Open", "High", "Low", "Close"]] *= 7.0
    df2 = _run(p2, bench, tmp_path / "b", _hooks([]))
    a = df[pd.to_datetime(df["date"]) <= cut].sort_values(["date", "ticker"]).reset_index(drop=True)
    b = df2[pd.to_datetime(df2["date"]) <= cut].sort_values(["date", "ticker"]).reset_index(drop=True)
    assert len(a) and len(a) == len(b)
    for col in ("old_score", "new_score", "new_action", "buckets", "rs_pct", "sector_rs_pct"):
        assert a[col].equals(b[col]), col
    # industry term: X has 2 members (min_members=2 here), Y has 1 -> none
    assert a.loc[a.ticker != "CCC.NS", "sector_rs_pct"].notna().all()
    assert a.loc[a.ticker == "CCC.NS", "sector_rs_pct"].isna().all()


def test_resume_skips_finished_years(tmp_path):
    prices, bench = _prices()
    seen: list = []
    first = _run(prices, bench, tmp_path, _hooks(seen))
    seen2: list = []
    again = _run(prices, bench, tmp_path, _hooks(seen2))
    assert seen and not seen2 and len(first) == len(again)


def test_summary_math():
    df = pd.DataFrame({
        "new_action": ["BUY", "BUY", "BUY", "SELL"],
        "market": ["rising", "rising", "falling", "rising"],
        "buckets": ["breakout|bounce_watch", "", "breakout", ""],
    })
    for h in lr.HORIZONS:
        df[f"fwd_{h}d"] = [10.0, -2.0, 4.0, -5.0]
        df[f"ex_{h}d"] = [3.0, -1.0, 2.0, -4.0]
        df[f"exew_{h}d"] = [1.0, 1.0, 1.0, 1.0]
    s = lr.summarize(df, "new_action")
    q = s[(s.new_action == "BUY") & (s.horizon == 5)].set_index("market")
    assert q.loc["all", "n"] == 3
    assert q.loc["all", "hit_rate"] == pytest.approx(2 / 3)
    assert q.loc["all", "mean_excess"] == pytest.approx(4 / 3)
    assert q.loc["rising", "hit_rate"] == pytest.approx(0.5)
    assert q.loc["falling", "mean_fwd"] == pytest.approx(4.0)
    e = lr.explode_buckets(df)
    assert sorted(e["bucket"]) == ["breakout", "breakout", "bounce_watch", "none", "none"] or \
        sorted(e["bucket"]) == sorted(["breakout", "breakout", "bounce_watch", "none", "none"])
    assert "BUY" in lr._md_table(s, "new_action")


def test_rebalance_grid_anchored_at_start():
    d = lr.rebalance_dates(IDX, IDX[10], IDX[100], 5)
    assert d[0] == IDX[10] and d[1] == IDX[15] and d[-1] <= IDX[100]


def test_point_in_time_members_only(tmp_path):
    """members(date): only that day's index members are scored and make up the equal-weight yardstick."""
    prices, bench = _prices()
    cut = pd.Timestamp("2021-06-30")

    def members(d):
        return frozenset({"AAA.NS", "BBB.NS"} if d <= cut else {"AAA.NS", "CCC.NS"})
    df = _run(prices, bench, tmp_path, _hooks([]), members=members)
    early, late = df[pd.to_datetime(df["date"]) <= cut], df[pd.to_datetime(df["date"]) > cut]
    assert set(early["ticker"]) == {"AAA.NS", "BBB.NS"} and set(late["ticker"]) == {"AAA.NS", "CCC.NS"}
    for _, g in df.dropna(subset=["exew_5d"]).groupby("date"):   # members' average: excesses net to zero
        assert g["exew_5d"].mean() == pytest.approx(0.0, abs=1e-9)
