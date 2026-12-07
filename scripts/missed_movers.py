"""scripts/missed_movers.py — which big movers of the last session did the app miss, and why.

Read-only. For the last session in the price store (data/price_store.py, filled 18:30 IST),
lists stocks that moved >= MIN_MOVE % (up or down) and says, for each, whether the app
logged it that day (verdict_log), what it scored (daily_scores) and a one-word reason:
  caught         logged as a BUY-side call (for an up move) / AVOID-side (for a down move)
  logged_other   logged, but with the other or a neutral call
  scored_low     scored that day but not logged (score below the lists' cut)
  not_scored     not in that day's score snapshot (outside the universe or the scan failed)
No AI, no network: the VM's day report includes this so the evening review can read it.

Usage:  py scripts/missed_movers.py [--min-move 5] [--top N]  (default: every mover)
"""
from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

BULL = ("BUY", "STRONG BUY", "ACCUMULATE", "BULLISH")
BEAR = ("AVOID", "SELL", "REDUCE", "BEARISH")


def _base(t: str) -> str:
    return str(t or "").upper().removesuffix(".NS").removesuffix(".BO")


def classify(move: float, ledger_calls: list, score_row) -> str:
    """Reason a mover was caught or missed (pure, tested)."""
    if ledger_calls:
        want = BULL if move > 0 else BEAR
        hit = any(any(w in str(c).upper() for w in want) for c in ledger_calls)
        return "caught" if hit else "logged_other"
    return "scored_low" if score_row is not None else "not_scored"


def session_moves(min_move: float):
    """[(symbol, date, pct)] for the store's last session, |pct| >= min_move."""
    from data import price_store as ps
    with ps._ts()._get_conn() as conn:
        cur = conn.cursor()
        cur.execute(f"SELECT MAX(date) FROM {ps._TABLE} WHERE symbol NOT LIKE '^%'")
        last = (cur.fetchone() or [None])[0]
        if not last:
            return None, []
        cur.execute(f"""
            SELECT b.symbol, b.close,
                   (SELECT p.close FROM {ps._TABLE} p WHERE p.symbol = b.symbol AND p.date < b.date
                    ORDER BY p.date DESC LIMIT 1)
            FROM {ps._TABLE} b WHERE b.date = ? AND b.symbol NOT LIKE '^%'""", (last,))
        out = []
        for sym, close, prev in cur.fetchall():
            if close and prev:
                pct = (close / prev - 1) * 100
                if abs(pct) >= min_move:
                    out.append((sym, last, pct))
    return last, out


def _day_rows(sql: str, day: str) -> list:
    import trade_store as ts
    try:
        with ts._get_conn() as conn:
            cur = conn.cursor()
            cur.execute(ts._q(sql), (day,))
            return cur.fetchall()
    except Exception as e:                      # a missing table reads as "nothing logged"
        print(f"(could not read: {type(e).__name__}: {str(e)[:120]})")
        return []


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--min-move", type=float, default=5.0)
    ap.add_argument("--top", type=int, default=None)
    a = ap.parse_args()

    day, moves = session_moves(a.min_move)
    if not day:
        print("Missed movers: the price store is empty.")
        return 0
    calls: dict = {}
    for t, verdict, action, source in _day_rows(
            "SELECT ticker, verdict, composite_action, source FROM verdict_log WHERE logged_date = ?", day):
        calls.setdefault(_base(t), []).append(f"{verdict or action} ({source})")
    scores = {_base(t): (s, act) for t, s, act in _day_rows(
        "SELECT ticker, score, action FROM daily_scores WHERE logged_date = ?", day)}

    moves.sort(key=lambda m: -abs(m[2]))
    counts: dict = {}
    lines = []
    for sym, _, pct in moves:
        b = _base(sym)
        reason = classify(pct, calls.get(b, []), scores.get(b))
        counts[reason] = counts.get(reason, 0) + 1
        s = scores.get(b)
        lines.append(f"  {b:<14} {pct:+6.1f}%  {reason:<13} score {s[0] if s else '-'} "
                     f"{(s[1] if s else '') or ''}  {'; '.join(calls.get(b, []))[:60]}")
    ups = sum(1 for m in moves if m[2] > 0)
    print(f"Missed movers for {day}: {len(moves)} stocks moved {a.min_move:.0f}% or more "
          f"({ups} up, {len(moves) - ups} down). " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))
    if not scores:
        print("  note: no daily score snapshot for this day yet, so 'scored_low' cannot show.")
    print("\n".join(lines[:a.top]))
    return 0


if __name__ == "__main__":
    assert classify(6.0, ["BUY (shadow_auto)"], None) == "caught"
    assert classify(-6.0, ["BUY (shadow_auto)"], None) == "logged_other"
    assert classify(6.0, [], (55, "HOLD")) == "scored_low"
    assert classify(6.0, [], None) == "not_scored"
    sys.exit(main())
