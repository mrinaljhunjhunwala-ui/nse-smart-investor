import numpy as np
import pandas as pd
import pytest

from analysis.lab import classify, cross_sectional_rs, score_stock_100, sector_rs


def _df(closes, vols=None):
    c = np.asarray(closes, dtype=float)
    idx = pd.bdate_range("2024-01-01", periods=len(c))
    v = np.full(len(c), 1e5) if vols is None else np.asarray(vols, dtype=float)
    return pd.DataFrame({"Open": c, "High": c * 1.005, "Low": c * 0.995, "Close": c, "Volume": v}, index=idx)


def _trend(n, drift, seed=1):
    rng = np.random.default_rng(seed)
    r = drift + rng.normal(0, 0.01, n)
    c = 100 * np.exp(np.cumsum(r))
    vols = np.where(r > 0, 1.5e5, 0.8e5) if drift > 0 else np.where(r < 0, 1.5e5, 0.8e5)
    return c, vols


def test_uptrend_stage2_high_score():
    s = score_stock_100(_df(*_trend(300, 0.003)), rs_pct=90)
    assert s["stage"] == 2
    assert s["total"] >= 68 and s["action"] in ("BUY", "STRONG BUY")
    assert s["coverage"] == 1.0 and 0 <= s["total"] <= 100


def test_downtrend_stage4_never_buy():
    s = score_stock_100(_df(*_trend(300, -0.003)), rs_pct=100)
    assert s["stage"] == 4
    assert s["action"] in ("AVOID", "SELL")


def test_no_lookahead():
    df = _df(*_trend(320, 0.002))
    a = score_stock_100(df.iloc[:280], rs_pct=50)
    b = score_stock_100(df.iloc[:320].iloc[:280], rs_pct=50)
    assert a == b
    df2 = pd.concat([df.iloc[:280], _df(np.full(40, 1.0)).set_index(df.index[280:])])
    assert score_stock_100(df2.iloc[:280], rs_pct=50) == a


def test_missing_volume_and_short_history():
    df = _df(*_trend(300, 0.002)).drop(columns=["Volume"])
    s = score_stock_100(df)
    assert s["parts"]["volume"] == 10 and s["coverage"] == 0.6
    short = score_stock_100(_df(np.linspace(100, 120, 30)))
    assert short["action"] in ("WATCH", "AVOID", "SELL") and short["coverage"] == 0
    assert score_stock_100(pd.DataFrame())["action"] in ("WATCH", "AVOID", "SELL")
    assert classify(pd.DataFrame(), short) == []


def test_flat_series_no_buckets():
    df = _df(np.full(300, 100.0))
    assert classify(df, score_stock_100(df)) == []


def test_breakout_bucket():
    c, v = _trend(260, 0.003)
    c = np.concatenate([c, np.full(25, c[-1]), [c[-1] * 1.05]])
    v = np.concatenate([v, np.full(25, 1e5), [3e5]])
    df = _df(c, v)
    df.iloc[-1, df.columns.get_loc("High")] = c[-1] * 1.002
    s = score_stock_100(df)
    assert s["stage"] == 2
    assert "breakout" in [b["bucket"] for b in classify(df, s)]


def test_dip_bucket_needs_sharp_2_day_fall_in_an_uptrend():
    c, v = _trend(260, 0.003)
    dip = np.concatenate([c, [c[-1] * 0.97, c[-1] * 0.94]])           # two sharp down days
    out = classify(_df(dip), {"stage": 2, "action": "BUY"})
    d = [b for b in out if b["bucket"] == "dip"]
    assert d and d[0]["rsi2"] < 10 and "2-day RSI" in d[0]["reason"]
    assert "dip" not in [b["bucket"] for b in classify(_df(dip), {"stage": 3, "action": "WATCH"})]   # uptrend only
    assert "dip" not in [b["bucket"] for b in classify(_df(c), {"stage": 2, "action": "BUY"})]       # no fall


def test_next_day_odds_line():
    from analysis.lab import watchlist_rules as W
    assert W.odds_group("dip", 90) == "dip_85" and W.odds_group("dip", 75) == "dip_70"
    assert W.odds_group("dip", 50) == "dip_lt70" and W.odds_group("breakout", 50) == "breakout"
    assert W.odds_group("breakdown", 50) is None and W.odds_line("breakdown", 50) is None
    o = W.odds("dip", 90)
    assert o["dates"] > 100 and 0 < o["up_pct"] < 100 and o["lead1_net"] < o["lead1_gross"]
    line = W.odds_line("dip", 90)
    assert f"{o['up_pct']:.0f} times out of 100" in line and "after charges" in line


def test_breakdown_bucket():
    df = _df(*_trend(300, -0.003))
    out = classify(df, score_stock_100(df))
    assert any(b["bucket"] == "breakdown" and "Stage 4" in b["reason"] for b in out)


def _divergence_series(bullish):
    # sharp fall to low A, bounce, then slow drift to a slightly lower low B
    seg = np.concatenate([np.full(60, 100.0), np.linspace(100, 80, 8), np.linspace(80, 88, 8),
                          np.linspace(88, 79, 12), np.linspace(79, 82, 4)])
    return seg if bullish else 200 - seg


def test_bounce_watch_bucket():
    df = _df(_divergence_series(True))
    assert "bounce_watch" in [b["bucket"] for b in classify(df, {"stage": 1, "action": "WATCH"}, include_unproven=True)]
    assert "bounce_watch" not in [b["bucket"] for b in classify(df, {"stage": 1, "action": "WATCH"})]


def test_top_warning_bucket():
    df = _df(_divergence_series(False))
    assert "top_warning" in [b["bucket"] for b in classify(df, {"stage": 3, "action": "WATCH"}, include_unproven=True)]


def test_cross_sectional_rs_order():
    idx = pd.bdate_range("2024-01-01", periods=300)
    closes = {t: pd.Series(100 * np.exp(np.arange(300) * d), index=idx)
              for t, d in (("A", 0.002), ("B", 0.0), ("C", -0.002))}
    rs = cross_sectional_rs(closes)
    assert rs["A"] > rs["B"] > rs["C"] and rs["A"] == 100


def test_sector_rs_within_and_group_rank():
    idx = pd.bdate_range("2024-01-01", periods=300)
    closes, sectors = {}, {}
    for g, drift in (("Strong", 0.002), ("Weak", 0.0)):
        for i in range(5):
            t = f"{g}{i}"
            closes[t] = pd.Series(100 * np.exp(np.arange(300) * (drift + 0.0001 * i)), index=idx)
            sectors[t] = g
    for t, sec in (("Tiny0", "Tiny"), ("Tiny1", "Tiny"), ("Unk", "Other")):
        closes[t], sectors[t] = closes["Strong4"], sec
    out = sector_rs(closes, sectors)
    assert set(out) == {f"{g}{i}" for g in ("Strong", "Weak") for i in range(5)}  # <5 members / Other: none
    # within-industry rank 20..100, industry rank 100 (Strong) or 50 (Weak), averaged
    assert out["Strong4"] == 100 and out["Strong0"] == 60
    assert out["Weak4"] == 75 and out["Weak0"] == 35
    assert sector_rs({}, {}) == {}


def test_sector_rs_blend_in_rel_strength():
    df = _df(*_trend(300, 0.002))
    alone = score_stock_100(df, rs_pct=80)["parts"]["rel_strength"]
    mixed = score_stock_100(df, rs_pct=80, sector_rs_pct=40)
    assert alone == 16 and mixed["parts"]["rel_strength"] == 14   # 0.75*80 + 0.25*40 = 70 -> 14/20
    assert any("industry" in r for r in mixed["reasons"])
    assert score_stock_100(df, rs_pct=80, sector_rs_pct=float("nan"))["parts"]["rel_strength"] == 16


def test_steady_rise_score_matches_the_faceoff_definition():
    """sign(slope) x R² of a line through 126 days of log price, then a percentile among the day's stocks."""
    from analysis.lab.score100 import smooth_trend, steady_rise_scores
    rng = np.random.default_rng(1)
    even = pd.Series(100 * np.exp(np.arange(200) * 0.002))
    noisy = pd.Series(100 * np.exp(np.arange(200) * 0.002 + rng.normal(0, 0.03, 200)))
    assert smooth_trend(even) == pytest.approx(1.0) and smooth_trend(even[::-1].reset_index(drop=True)) == \
        pytest.approx(-1.0)
    assert 0 < smooth_trend(noisy) < 0.9 and smooth_trend(even[:125]) is None
    y = np.log(noisy.to_numpy()[-126:])                      # the face-off's own formula
    x = np.arange(126.0) - 62.5
    yc = y - y.mean()
    assert smooth_trend(noisy) == pytest.approx(np.sign(x @ yc) * (x @ yc) ** 2 / ((x @ x) * (yc @ yc)))
    assert smooth_trend(pd.concat([noisy, pd.Series([1e9])]).iloc[:-1]) == smooth_trend(noisy)   # no look-ahead
    assert steady_rise_scores({"A": 0.9, "B": 0.1, "C": None, "D": -0.5}) == pytest.approx(
        {"A": 100.0, "B": 200 / 3, "D": 100 / 3})
    assert steady_rise_scores({}) == {}


def test_long_climb_score_matches_the_picking_test_definition():
    """(6-month + 12-month log rise, both ending 21 sessions ago) / one year's daily swing; ranked as a percentile."""
    from analysis.lab.score100 import climb_per_swing, percentile_scores
    c = pd.Series(100 * np.exp(np.cumsum(np.random.default_rng(3).normal(0.001, 0.02, 400))))
    lr = np.log(c).diff()                                    # the test's own formula
    want = (np.log(c.shift(21) / c.shift(147)) + np.log(c.shift(21) / c.shift(252))) / lr.rolling(252).std()
    assert climb_per_swing(c) == pytest.approx(want.iloc[-1])
    assert climb_per_swing(c.iloc[:300]) == pytest.approx(want.iloc[299])        # no look-ahead
    assert climb_per_swing(c.iloc[:252]) is None and climb_per_swing(pd.Series([100.0] * 300)) is None
    assert percentile_scores({"A": 3.0, "B": 1.0, "C": None}) == {"A": 100.0, "B": 50.0}
