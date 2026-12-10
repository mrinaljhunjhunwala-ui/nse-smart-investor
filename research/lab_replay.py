"""
research/lab_replay.py - history replay: OLD composite score vs NEW lab score.

For every rebalance date t (every --step trading days) and every ticker, scores
the stock using ONLY bars up to t with analysis.score (old) and analysis.lab
(new score + watchlist buckets), then records forward returns at 1/5/20/60
trading days, excess vs Nifty (^NSEI) and vs the equal-weight universe average,
plus the market direction at t (Nifty vs 200DMA, share of stocks above 50DMA).
READ-ONLY with respect to the model; analysis/score.py is never modified.

Price source: data.fetcher.fetch_single(period="10y") (the fetcher's own tiers),
saved one pickle per ticker in --cache-dir, so re-runs and resumes need no
network. 10y is the longest period the fetcher supports, so early-start dates
lose ~1y to indicator warm-up (first usable bar needs 250 sessions of history).

Resumable: one file per calendar year (OUT/rows/rows_YYYY.csv). Existing years
are skipped unless --force. The summary is rebuilt from all year files.

Run (repo root, Windows):
    set PYTHONUTF8=1
    py -m research.lab_replay --start 2016-01-01 --end 2026-12-31 --step 5 ^
        --cache-dir "D:\\Kashti Claude\\_tmp\\lab_replay_prices"
Outputs (default reports/lab_replay/): rows/rows_YYYY.csv, rows_all.csv, summary.md
Single process on purpose (laptop heat). Use --limit N for a quick pipeline check.
"""
from __future__ import annotations

import argparse
import functools
import os
import sys
import time
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional

import numpy as np
import pandas as pd

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

HORIZONS = (1, 5, 20, 60)
MIN_BARS = 250           # SMA200 + momentum lookback must be valid at t
BENCH = "^NSEI"
OHLCV = ["Open", "High", "Low", "Close", "Volume"]
OLD_BANDS = [0, 30, 40, 50, 60, 70, 91]          # old score is 0-90
NEW_BANDS = [0, 30, 40, 50, 60, 70, 80, 101]     # new score is 0-100
_NEUTRAL_VIX = {"regime": "normal", "vix": None, "allow_buy": True}


@dataclass
class Hooks:
    """Injectable scorers (real ones by default; tests pass fakes)."""
    enrich: Callable          # (ohlcv_df, bench_df) -> df with indicators (causal)
    old: Callable             # (enriched_slice, ticker, sector) -> (score, action)
    new: Callable             # (ohlcv_slice, rs_pct, sector_rs_pct) -> dict
    rs: Callable              # (dict[ticker, close_series]) -> dict[ticker, 0-100]
    classify: Callable        # (ohlcv_slice, new_score_dict) -> [{"bucket", "reason"}]
    # (dict[ticker, close_series], dict[ticker, sector]) -> dict[ticker, 0-100]; None = no industry term
    sector_rs: Optional[Callable] = None


def default_hooks() -> Hooks:
    from analysis.lab import score100, watchlist_rules
    from analysis.score import score_dataframe
    from utils.indicators import add_all_indicators, add_relative_strength

    def enrich(df, bench):
        df = add_all_indicators(df)
        return add_relative_strength(df, bench) if bench is not None and len(bench) else df

    def old(df, ticker, sector):
        cs = score_dataframe(df, ticker, vix_info=_NEUTRAL_VIX, sector_rank=7, sector=sector)
        return float(cs.score), str(cs.action)

    return Hooks(enrich, old, score100.score_stock_100, score100.cross_sectional_rs,
                 lambda df, sc: watchlist_rules.classify(df, sc, include_unproven=True),
                 score100.sector_rs)


# --------------------------------------------------------------------- prices
def _clean(df: Optional[pd.DataFrame]) -> Optional[pd.DataFrame]:
    if df is None or df.empty:
        return None
    df = df.copy()
    idx = pd.DatetimeIndex(df.index)
    df.index = (idx.tz_localize(None) if idx.tz is not None else idx).normalize()
    df = df[~df.index.duplicated(keep="last")].sort_index()
    return df.dropna(subset=["Close"])


def load_prices(tickers: List[str], cache_dir: str, period: str = "10y",
                fetch: Optional[Callable] = None, pause: float = 0.3) -> Dict[str, pd.DataFrame]:
    """ticker -> OHLCV frame, from cache_dir pickles; network only for misses."""
    os.makedirs(cache_dir, exist_ok=True)
    out: Dict[str, pd.DataFrame] = {}
    for tk in tickers:
        p = os.path.join(cache_dir, tk.replace("^", "_").replace("/", "_") + ".pkl")
        df = None
        if os.path.exists(p):
            df = pd.read_pickle(p)
        else:
            if fetch is None:
                from data.fetcher import fetch_single as fetch
            try:
                df = _clean(fetch(tk, period=period))
                if df is not None:
                    df.to_pickle(p)
            except Exception as e:
                print(f"  {tk}: fetch failed ({type(e).__name__}: {e})", flush=True)
            time.sleep(pause)
        if df is not None and len(df) >= MIN_BARS:
            out[tk] = df
    return out


# ------------------------------------------------------------------- replay
def rebalance_dates(bench_index: pd.DatetimeIndex, start, end, step: int) -> pd.DatetimeIndex:
    """Every step-th Nifty session in [start, end], anchored at the first one
    (so the grid is identical across resumed runs with the same --start)."""
    idx = bench_index[(bench_index >= pd.Timestamp(start)) & (bench_index <= pd.Timestamp(end))]
    return idx[::max(1, int(step))]


def market_tags(bench: pd.DataFrame, aligned: pd.DataFrame) -> pd.DataFrame:
    """Per bench date: Nifty above its 200DMA, and share of stocks above their 50DMA (causal)."""
    c = bench["Close"].astype(float)
    sma = c.rolling(200).mean()
    above = (c > sma).astype(float).where(sma.notna())
    sma50 = aligned.rolling(50).mean()
    breadth = (aligned > sma50).astype(float).where(sma50.notna()).mean(axis=1)
    return pd.DataFrame({"nifty_above_200": above, "breadth50": breadth})


def _fwd(arr: np.ndarray, j: int, h: int) -> float:
    return (arr[j + h] / arr[j] - 1.0) * 100.0 if j + h < len(arr) and arr[j] > 0 else np.nan


def replay_year(year: int, dates: pd.DatetimeIndex, prices: Dict[str, pd.DataFrame],
                bench: pd.DataFrame, sectors: Dict[str, str], hooks: Hooks,
                aligned: pd.DataFrame, tags: pd.DataFrame,
                members: Optional[Callable] = None) -> pd.DataFrame:
    """All (ticker, date) rows for the rebalance dates of one calendar year.

    members(date) -> set of tickers in the index that day (point-in-time universe). When given, only
    members are scored, ranked and averaged into the equal-weight yardstick (no survivorship bias)."""
    dates = dates[dates.year == year]
    if not len(dates):
        return pd.DataFrame()
    bidx = bench.index
    jpos = bidx.get_indexer(dates)
    pos = {tk: df.index.get_indexer(dates) for tk, df in prices.items()}
    mem = {k: (members(t) if members else None) for k, t in enumerate(dates)}

    def _in(tk, k):
        return mem[k] is None or tk in mem[k]

    # Phase A: cross-sectional RS and industry term per date (all tickers, closes up to t only).
    rs_at, srs_at = {}, {}
    for k in range(len(dates)):
        closes = {tk: prices[tk]["Close"].iloc[: p[k] + 1]
                  for tk, p in pos.items() if p[k] >= 0 and p[k] + 1 >= MIN_BARS and _in(tk, k)}
        rs_at[k] = hooks.rs(closes) if closes else {}
        srs_at[k] = hooks.sector_rs(closes, sectors) if closes and hooks.sector_rs else {}

    # forward returns of the equal-weight universe and of Nifty (percent)
    bc = bench["Close"].astype(float)
    fr = {h: (aligned.shift(-h) / aligned - 1.0) * 100.0 for h in HORIZONS}
    ew = {h: fr[h].mean(axis=1) for h in HORIZONS}
    ew_k = {}   # equal-weight of that day's members only
    for k in range(len(dates)):
        if mem[k] is not None:
            cols = [c for c in aligned.columns if c in mem[k]]
            ew_k[k] = {h: fr[h].iloc[int(jpos[k])][cols].mean() for h in HORIZONS}
    nf = {h: (bc.shift(-h) / bc - 1.0) * 100.0 for h in HORIZONS}

    rows: List[dict] = []
    fails = {"old": 0, "new": 0}
    for tk, raw in prices.items():
        p = pos[tk]
        if not ((p >= 0) & (p + 1 >= MIN_BARS)).any():
            continue
        sector = sectors.get(tk, "Other")
        enr = hooks.enrich(raw, bench)
        carr = aligned[tk].values
        for k, t in enumerate(dates):
            i = p[k]
            if i < 0 or i + 1 < MIN_BARS or not _in(tk, k):
                continue
            sl = raw.iloc[: i + 1][OHLCV]
            try:
                o_score, o_action = hooks.old(enr.iloc[: i + 1], tk, sector)
            except Exception:
                fails["old"] += 1
                o_score, o_action = np.nan, ""
            try:
                nsc = hooks.new(sl, rs_at[k].get(tk), srs_at[k].get(tk))
                bks = [b["bucket"] for b in (hooks.classify(sl, nsc) or [])]
            except Exception:
                fails["new"] += 1
                continue
            j = int(jpos[k])
            row = {"date": t.date().isoformat(), "ticker": tk, "sector": sector,
                   "old_score": o_score, "old_action": o_action,
                   "new_score": float(nsc["total"]), "new_action": nsc.get("action", ""),
                   "new_stage": nsc.get("stage", ""), "buckets": "|".join(bks),
                   "rs_pct": rs_at[k].get(tk, np.nan),
                   "sector_rs_pct": srs_at[k].get(tk, np.nan),
                   "nifty_above_200": tags["nifty_above_200"].iloc[j],
                   "breadth50": tags["breadth50"].iloc[j]}
            for h in HORIZONS:
                f = _fwd(carr, j, h)
                row[f"fwd_{h}d"] = f
                row[f"ex_{h}d"] = f - nf[h].iloc[j]
                row[f"exew_{h}d"] = f - (ew_k[k][h] if k in ew_k else ew[h].iloc[j])
            rows.append(row)
    if fails["old"] or fails["new"]:
        print(f"  {year}: scorer failures old={fails['old']} new={fails['new']}", flush=True)
    return pd.DataFrame(rows)


def run_replay(prices: Dict[str, pd.DataFrame], bench: pd.DataFrame, sectors: Dict[str, str],
               start, end, step: int, out_dir: str, hooks: Hooks, force: bool = False,
               members: Optional[Callable] = None) -> pd.DataFrame:
    rows_dir = os.path.join(out_dir, "rows")
    os.makedirs(rows_dir, exist_ok=True)
    dates = rebalance_dates(bench.index, start, end, step)
    aligned = pd.DataFrame({tk: df["Close"].astype(float).reindex(bench.index).ffill(limit=5)
                            for tk, df in prices.items()})
    tags = market_tags(bench, aligned)
    parts = []
    for year in sorted(set(dates.year)):
        path = os.path.join(rows_dir, f"rows_{year}.csv")
        if os.path.exists(path) and not force:
            print(f"{year}: cached, skipping", flush=True)
        else:
            t0 = time.time()
            df = replay_year(year, dates, prices, bench, sectors, hooks, aligned, tags, members)
            df.to_csv(path, index=False)
            print(f"{year}: {len(df)} rows [{time.time() - t0:.0f}s]", flush=True)
        try:
            parts.append(pd.read_csv(path))
        except pd.errors.EmptyDataError:
            pass
    parts = [p for p in parts if len(p)]
    return pd.concat(parts, ignore_index=True) if parts else pd.DataFrame()


# ------------------------------------------------------------------ summary
def add_market_and_bands(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    df["market"] = np.where(df["nifty_above_200"].isna(), "unknown",
                            np.where(df["nifty_above_200"].astype(float) > 0, "rising", "falling"))
    df["old_band"] = pd.cut(df["old_score"], OLD_BANDS, right=False).astype(str)
    df["new_band"] = pd.cut(df["new_score"], NEW_BANDS, right=False).astype(str)
    return df


def explode_buckets(df: pd.DataFrame) -> pd.DataFrame:
    """One row per (stock-date, bucket); rows with no bucket get 'none'."""
    d = df.copy()
    d["bucket"] = d["buckets"].fillna("").map(lambda s: [b for b in str(s).split("|") if b] or ["none"])
    return d.explode("bucket")


def summarize(df: pd.DataFrame, by: str) -> pd.DataFrame:
    """Per group x market (incl. 'all') x horizon: n, hit rate (beat Nifty), mean fwd,
    mean excess vs Nifty, mean excess vs equal-weight universe."""
    out = []
    for g, gd in df.groupby(by, dropna=False):
        for mk, md in [("all", gd)] + [(m, x) for m, x in gd.groupby("market")]:
            for h in HORIZONS:
                ex = md[f"ex_{h}d"].dropna()
                out.append({by: g, "market": mk, "horizon": h, "n": len(ex),
                            "hit_rate": float((ex > 0).mean()) if len(ex) else np.nan,
                            "mean_fwd": md[f"fwd_{h}d"].dropna().mean(),
                            "mean_excess": ex.mean() if len(ex) else np.nan,
                            "mean_excess_ew": md[f"exew_{h}d"].dropna().mean()})
    return pd.DataFrame(out)


def _md_table(s: pd.DataFrame, by: str) -> str:
    lines = [f"| {by} | market | " + " | ".join(f"{h}d n / hit% / exc%" for h in HORIZONS) + " |",
             "|---|---|" + "---|" * len(HORIZONS)]
    for (g, mk), gd in s.groupby([by, "market"], sort=True):
        cells = []
        for h in HORIZONS:
            r = gd[gd["horizon"] == h]
            if r.empty or r["n"].iloc[0] == 0:
                cells.append("-")
            else:
                r = r.iloc[0]
                cells.append(f"{int(r['n'])} / {r['hit_rate'] * 100:.0f} / {r['mean_excess']:+.2f}")
        lines.append(f"| {g} | {mk} | " + " | ".join(cells) + " |")
    return "\n".join(lines)


def write_summary(df: pd.DataFrame, path: str) -> None:
    df = add_market_and_bands(df)
    parts = ["# Lab replay: old score vs new lab score\n",
             f"Rows: {len(df)} | tickers: {df['ticker'].nunique()} | dates: {df['date'].nunique()} "
             f"({df['date'].min()} to {df['date'].max()})\n",
             "hit% = share of rows beating Nifty over the horizon; exc% = mean excess return vs Nifty "
             "(percentage points). Market: rising = Nifty above its 200DMA at t. "
             "Overlapping windows: treat as ranking evidence, not independent trials.\n",
             "Market split of rows: " + ", ".join(f"{k}={v}" for k, v in df["market"].value_counts().items()) + "\n"]
    for title, d, by in [("Old action", df, "old_action"), ("New action", df, "new_action"),
                         ("New bucket (a row counts once per bucket)", explode_buckets(df), "bucket"),
                         ("Old score band", df, "old_band"), ("New score band", df, "new_band")]:
        parts += [f"\n## {title}\n", _md_table(summarize(d, by), by)]
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(parts) + "\n")


# --------------------------------------------------------------------- main
def _pit_members() -> Callable:
    from data import historical_universe as hu

    @functools.lru_cache(maxsize=None)
    def members(d) -> frozenset:
        return frozenset(f"{s}.NS" for s in hu.members_on(d.date()))
    return members


def main() -> None:
    ap = argparse.ArgumentParser(description="Replay old score vs new lab score over history.")
    ap.add_argument("--start", default="2016-01-01")
    ap.add_argument("--end", default="2026-12-31")
    ap.add_argument("--tickers-file", default=None, help="one ticker per line (default: nifty500 universe)")
    ap.add_argument("--step", type=int, default=5, help="rebalance every N trading days")
    ap.add_argument("--cache-dir", default=os.path.join(_ROOT, "reports", "lab_replay", "prices"))
    ap.add_argument("--out", default=os.path.join(_ROOT, "reports", "lab_replay"))
    ap.add_argument("--period", default="10y")
    ap.add_argument("--limit", type=int, default=0, help="cap ticker count (0 = all)")
    ap.add_argument("--force", action="store_true", help="recompute years that already have a rows file")
    ap.add_argument("--pit", action="store_true",
                    help="point-in-time Nifty 500 (data/historical): members then, incl. stocks that left")
    args = ap.parse_args()

    from data.universe import get_sector, get_universe
    if args.tickers_file:
        with open(args.tickers_file, encoding="utf-8") as fh:
            tickers = [x.strip() for x in fh if x.strip() and not x.startswith("#")]
    elif args.pit:
        from data import historical_universe as hu
        tickers = [f"{s}.NS" for s in hu.all_symbols_ever()]
    else:
        tickers = list(get_universe("nifty500"))
    if args.limit:
        tickers = tickers[: args.limit]
    os.makedirs(args.out, exist_ok=True)

    print(f"Loading prices for {len(tickers)} tickers (cache: {args.cache_dir})", flush=True)
    bench = load_prices([BENCH], args.cache_dir, args.period).get(BENCH)
    if bench is None:
        sys.exit("Nifty (^NSEI) history unavailable - cannot replay.")
    prices = load_prices(tickers, args.cache_dir, args.period)
    print(f"Usable tickers: {len(prices)}/{len(tickers)}", flush=True)
    sectors = {tk: get_sector(tk) for tk in prices}

    df = run_replay(prices, bench, sectors, args.start, args.end, args.step,
                    args.out, default_hooks(), force=args.force, members=_pit_members() if args.pit else None)
    if df.empty:
        sys.exit("No rows produced.")
    df.to_csv(os.path.join(args.out, "rows_all.csv"), index=False)
    write_summary(df, os.path.join(args.out, "summary.md"))
    print(f"Wrote {len(df)} rows and summary.md to {args.out}")


if __name__ == "__main__":
    main()
