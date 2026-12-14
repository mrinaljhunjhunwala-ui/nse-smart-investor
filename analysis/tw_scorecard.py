"""Settled-pick statistics for the Tomorrow's Watchlist scorecard.

Pure: takes (direction, return %, Nifty return %) triples and returns plain
dicts, so the page stays a thin view and the maths is unit-testable.

Why a "vs Nifty" view: a raw hit rate rewards being on the market's side. In
a falling tape most stocks fall, so down-calls hit without any stock-picking
skill. Subtracting Nifty's move over the same window separates the two.
"""
from __future__ import annotations

import math
from typing import Iterable, Optional

Triple = tuple  # (direction: +1/-1, ret_pct, nifty_ret_pct or None)


def _f(v) -> Optional[float]:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def settle_stats(rows: Iterable[Triple], band: float = 2.0) -> dict:
    """Hit/Miss/Flat on the ±band rule plus Nifty-relative figures.

    `with_setup` is the return signed by direction (positive = moved the way
    the setup pointed). `vs_nifty` is the same after subtracting Nifty's move;
    rows without a Nifty return are left out of the vs-Nifty figures only.
    `worst` is the most negative with-setup move (close to close, not intraday).
    """
    hit = miss = flat = 0
    with_setup: list = []
    vs_nifty: list = []
    for d, ret, nifty in rows:
        r = _f(ret)
        if r is None or d not in (1, -1):
            continue
        s = d * r
        with_setup.append(s)
        if s >= band:
            hit += 1
        elif s <= -band:
            miss += 1
        else:
            flat += 1
        n_r = _f(nifty)
        if n_r is not None:
            vs_nifty.append(d * (r - n_r))
    n = len(with_setup)
    nv = len(vs_nifty)
    return {
        "n": n, "hit": hit, "miss": miss, "flat": flat,
        "hit_rate": hit / n * 100.0 if n else None,
        "mean_with": sum(with_setup) / n if n else None,
        "worst": min(with_setup) if n else None,
        "n_vs": nv,
        "beat_rate": sum(1 for x in vs_nifty if x > 0) / nv * 100.0 if nv else None,
        "mean_vs_nifty": sum(vs_nifty) / nv if nv else None,
    }


def split_by_market(rows: Iterable[Triple], band: float = 2.0) -> list:
    """settle_stats per (Nifty window up/down, setup direction).

    Returns [(market, side, stats)] in a fixed order, skipping empty cells.
    Rows without a Nifty return can't be placed and are dropped here.
    """
    cells: dict = {}
    for d, ret, nifty in rows:
        n_r = _f(nifty)
        if n_r is None or d not in (1, -1):
            continue
        key = ("Nifty up" if n_r >= 0 else "Nifty down", "bullish" if d > 0 else "bearish")
        cells.setdefault(key, []).append((d, ret, nifty))
    out = []
    for mk in ("Nifty down", "Nifty up"):
        for side in ("bearish", "bullish"):
            if (mk, side) in cells:
                out.append((mk, side, settle_stats(cells[(mk, side)], band)))
    return out


# ── Follow-through rules shared by the main and Lab Tomorrow's Watchlist pages ──
MOVE_BAND = 2.0   # % move that counts as following through / against the setup
BEARISH_ACTIONS = frozenset({"EXIT", "CAUTION", "AVOID", "SELL", "STRONG SELL"})
# dip / close are the Lab's buckets (both up-calls); the main app never logs them.
BUCKET_DIRECTION = {"breakout": 1, "reversal_bull": 1, "breakdown": -1, "reversal_bear": -1,
                    "dip": 1, "close": 1}


def setup_direction(action, score) -> int:
    """+1 for a bullish setup, -1 for a bearish one.

    Mirrors the breakdown gate in cache._tomorrow_watchlist (EXIT/CAUTION or
    score < 40). Fallback only, for picks logged before the bucket was tagged:
    a bearish-divergence pick from that era reads as bullish here.
    """
    sc = _f(score)
    if str(action or "").strip().upper() in BEARISH_ACTIONS or (sc is not None and sc < 40):
        return -1
    return 1


def row_direction(r: dict) -> int:
    """Direction of one ledger pick: its logged bucket, else the posture guess."""
    d = BUCKET_DIRECTION.get(str(r.get("bucket") or ""))
    return d if d is not None else setup_direction(r.get("composite_action"), r.get("composite_score"))


def verdict(direction: int, move, band: float = MOVE_BAND) -> str:
    """Hit / Miss / Flat against the ±band; Pending without a move."""
    if move is None:
        return "Pending"
    if direction * move >= band:
        return "Hit"
    if direction * move <= -band:
        return "Miss"
    return "Flat"


def settled_triples(records) -> list:
    """(direction, 5-day return, Nifty 5-day return) for settled ledger rows."""
    return [(row_direction(r), _f(r.get("ret_5d")), _f(r.get("nifty_ret_5d")))
            for r in records if _f(r.get("ret_5d")) is not None]


def follow_through_rate(ledger, band: float = MOVE_BAND):
    """(hit %, n, stats) over settled 5-day picks, one per (session, ticker),
    using the same ±band Hit rule as the Past results scorecard; hit % is None
    under 5. stats carries the vs-Nifty figures (settle_stats)."""
    if ledger is None or getattr(ledger, "empty", True) or "ret_5d" not in ledger.columns:
        return None, 0, {}
    df = ledger[ledger["ret_5d"].notna()]
    if "logged_date" in df.columns:
        df = df.drop_duplicates(["logged_date", "ticker"])
    stats = settle_stats(settled_triples(df.to_dict("records")), band)
    n = stats["n"]
    if n < 5:
        return None, n, stats
    return stats["hit_rate"], n, stats


def prior_picks(ledger, session_iso: str):
    """Ledger rows from sessions before `session_iso`, one row per (session, ticker),
    newest session first and by score within a session; None without a ledger."""
    if ledger is None or getattr(ledger, "empty", True) or "logged_date" not in ledger.columns:
        return None
    df = ledger.copy()
    df["logged_date"] = df["logged_date"].astype(str)
    df = df[df["logged_date"] < session_iso]
    if "composite_score" in df.columns:
        df = df.sort_values(["logged_date", "composite_score"], ascending=[False, False])
    return df.drop_duplicates(["logged_date", "ticker"])
