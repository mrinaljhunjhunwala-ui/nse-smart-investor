"""Should weak market breadth block the trend_up label? (G5, 2026-12-04)

Rules fixed before looking at results:
  cur : analysis.regime.classify_history(nifty, vix, breadth=None)   (what production does)
  A   : classify_history with breadth = % of study stocks above their 50-day average
  B   : cur, but trend_up -> range when that breadth is under 50
Judged on BUY / STRONG BUY observations that fall on cur == trend_up days, split by breadth
(A: under 60 vs not, B: under 50 vs not), using per-week means with Newey-West t, in both
alternating-quarter folds (adoption rule #235: t > 2 in both).

Usage:
  py -m research.regime_breadth_label --prices research/output/g5_prices.pkl

Educational research only; nothing here is investment advice.
"""
from __future__ import annotations

import argparse
import os
import sys

import numpy as np
import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from analysis.regime import classify_history  # noqa: E402

OUT_DIR = os.path.join(ROOT, "research", "output")


def load_prices(path, tickers):
    """Pickle cache of (stock closes, index closes); download once with yfinance if missing."""
    if not os.path.exists(path):
        import yfinance as yf  # lazy: only needed when the cache is missing
        parts = [yf.download(tickers[i:i + 60], start="2021-01-01", auto_adjust=True, progress=False,
                             threads=4)["Close"] for i in range(0, len(tickers), 60)]
        ix = yf.download(["^NSEI", "^INDIAVIX"], start="2021-01-01", auto_adjust=True,
                         progress=False)["Close"]
        pd.to_pickle((pd.concat(parts, axis=1), ix), path)
    return pd.read_pickle(path)


def nw(x, lags=4):
    """Newey-West t-stat of the mean."""
    x = np.asarray(x, float)
    x = x[~np.isnan(x)]
    n = len(x)
    if n < 8:
        return np.nan
    e = x - x.mean()
    v = e @ e / n
    for k in range(1, lags + 1):
        v += 2 * (1 - k / (lags + 1)) * (e[k:] @ e[:-k]) / n
    return x.mean() / np.sqrt(v / n)


def welch_nw(a, b):
    """t of the difference of weekly means, using each side's Newey-West variance."""
    va = (np.nanmean(a) / nw(a)) ** 2
    vb = (np.nanmean(b) / nw(b)) ** 2
    return (np.nanmean(a) - np.nanmean(b)) / np.sqrt(va + vb)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--obs", default=os.path.join(OUT_DIR, "regime_observations.csv"))
    ap.add_argument("--prices", default=os.path.join(OUT_DIR, "regime_breadth_label_prices.pkl"))
    ap.add_argument("--out", default=os.path.join(OUT_DIR, "regime_breadth_label.csv"))
    a = ap.parse_args(argv)

    obs = pd.read_csv(a.obs)
    obs["date"] = pd.to_datetime(obs["date"])
    tk = sorted(obs.ticker.unique())
    px, ix = load_prices(a.prices, tk)
    nifty = ix["^NSEI"].dropna()
    vix = ix["^INDIAVIX"].reindex(nifty.index).ffill()
    px = px.reindex(nifty.index)
    sma = px.rolling(50, min_periods=45).mean()
    ok = px.notna() & sma.notna()
    p50 = ((px > sma) & ok).sum(axis=1) / ok.sum(axis=1) * 100
    p50[ok.sum(axis=1) < 200] = np.nan
    print("tickers with prices", int(px.notna().any().sum()), "of", len(tk),
          "| breadth from", p50.first_valid_index().date(), "to", p50.index[-1].date())

    cur = classify_history(nifty, vix, None)
    A = classify_history(nifty, vix, p50)
    B = cur.copy()
    B[(cur == "trend_up") & (p50 < 50)] = "range"
    reg = pd.DataFrame({"cur": cur, "A": A, "B": B, "p50": p50})
    reg.to_csv(a.out)
    s = reg[reg.index >= "2022-07-13"]
    print("\nlabel days since Jul 2022\n",
          pd.DataFrame({c: s[c].value_counts() for c in ["cur", "A", "B"]}).fillna(0).astype(int))
    print("label changes:", {c: int((s[c] != s[c].shift()).sum() - 1) for c in ["cur", "A", "B"]})
    print("\nlast 10 sessions\n", reg.tail(10).round(1))

    for h in (5, 20):
        obs[f"nx{h}"] = obs[f"fwd_{h}d"] - obs.date.map((nifty.shift(-h) / nifty - 1) * 100)
        obs[f"ux{h}"] = obs[f"fwd_{h}d"] - obs.groupby("date")[f"fwd_{h}d"].transform("mean")
    obs["week"] = obs.date.dt.to_period("W")
    wl = reg.reindex(obs.date)
    for c in reg:
        obs[c] = wl[c].values
    buy = obs[obs.action.isin(["BUY", "STRONG BUY"])]

    print("\nBUY calls while current label = trend_up, split by breadth")
    up = buy[buy.cur == "trend_up"]
    q = up.date.dt.year * 4 + (up.date.dt.month - 1) // 3
    for nm, cut in (("A", 60), ("B", 50)):
        for fold in ("all", "even", "odd"):
            u = up if fold == "all" else up[q % 2 == (0 if fold == "even" else 1)]
            for m in ("fwd_5d", "fwd_20d", "nx20", "ux20"):
                w, st = u[u.p50 < cut], u[u.p50 >= cut]
                x, y = w.groupby("week")[m].mean().values, st.groupby("week")[m].mean().values
                print(f"{nm} <{cut}% {fold:4} {m:7} weak {np.nanmean(x):6.2f} ({len(x)}wk, n={len(w)}, "
                      f"hit {(w[m] > 0).mean():.0%})  healthy {np.nanmean(y):6.2f} ({len(y)}wk, "
                      f"n={len(st)}, hit {(st[m] > 0).mean():.0%})  diff {np.nanmean(x) - np.nanmean(y):6.2f} "
                      f"t={welch_nw(x, y):.2f}")

    print("\nScoring impact: dates where bear scoring would change")
    bear = {"trend_down", "risk_off"}
    for c in ("A", "B"):
        on = s[c].isin(bear)
        oc = s.cur.isin(bear)
        print(c, "bear released:", int((oc & ~on).sum()), "bear newly on:", int((~oc & on).sum()))
    d = obs[obs.cur.isin(bear) & ~obs.A.isin(bear)]
    ic = d.groupby("date")[["bl_mom20", "bl_rev5", "fwd_20d"]].apply(
        lambda g: pd.Series({k: g[k].corr(g.fwd_20d, method="spearman") for k in ("bl_mom20", "bl_rev5")}))
    print("A-released dates", len(ic), ic.mean().round(3).to_dict())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
