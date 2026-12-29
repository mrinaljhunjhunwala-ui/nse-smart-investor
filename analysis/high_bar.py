"""The high bar for main-app buys (owner, 17 Dec 2026; study HIGH_BAR_2026-12.md).

A stock is a buy for the App picks and Top Picks only when its 0-90 score is HIGH_BAR_SCORE or more
AND it is in an uptrend (the lab's trend stage 2). In 2017-2026 and 2005-2016 this beat the plain
"BUY at 65+" book in all 16 start weeks, mostly by holding more cash in weak markets. The score itself
is unchanged. Pure module: no Streamlit.
"""
from __future__ import annotations

import dataclasses
import math
from typing import Optional

HIGH_BAR_SCORE = 75
# Crash guard (owner, 23 Dec 2026): no buy within CRASH_SESSIONS sessions of a one-day fall of
# CRASH_DROP_PCT or worse (covers lower-circuit days, e.g. MANAKCOAT -20% on 22 Dec, -16% next day).
CRASH_DROP_PCT = -9.5   # owner, 23 Dec 2026: a 10% lower-circuit day closes ~-9.99% (SBCL 19 Dec), so -10.0 missed it
CRASH_SESSIONS = 3
_BUYS = ("STRONG BUY", "BUY")


def high_bar_reason(score, stage, worst_drop=None) -> Optional[str]:
    """None when the stock clears the bar; otherwise a plain-words reason it is not a buy yet.
    worst_drop: worst one-day % change of the last CRASH_SESSIONS sessions (None = not known)."""
    try:
        s = float(score)
    except (TypeError, ValueError):
        s = math.nan
    if math.isnan(s):
        return "No score yet"
    if s < HIGH_BAR_SCORE:
        return f"Score {s:.0f} is under the {HIGH_BAR_SCORE} buy bar"
    if stage is None:
        return "Trend not checked yet (the next scan adds it)"
    if int(stage) != 2:
        return f"Not in an uptrend (trend stage {int(stage)})"
    return crash_reason(worst_drop)


def crash_reason(worst_drop) -> Optional[str]:
    """Why a stock that just crashed is no buy, or None. Unknown never blocks."""
    try:
        drop = float(worst_drop)
    except (TypeError, ValueError):
        return None
    if drop <= CRASH_DROP_PCT:   # NaN compares False
        return (f"Fell {abs(drop):.0f}% in one day in the last {CRASH_SESSIONS} sessions "
                f"— no buy for {CRASH_SESSIONS} days after a crash")
    return None


def hold_after_crash(call, worst_drop):
    """A score or verdict object with its BUY turned into WATCH while the crash guard is on, so every page
    says the same as Top Picks. A copy: the score itself and the cached object stay as they were."""
    why = crash_reason(worst_drop)
    if why and getattr(call, "verdict", None) in _BUYS:
        return dataclasses.replace(call, verdict="WATCH", primary_reason=why)
    if why and getattr(call, "action", None) in _BUYS:
        return dataclasses.replace(call, action="WATCHLIST")
    return call
