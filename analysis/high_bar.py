"""The high bar for main-app buys (owner, 17 Dec 2026; study HIGH_BAR_2026-12.md).

A stock is a buy for the App picks and Top Picks only when its 0-90 score is HIGH_BAR_SCORE or more
AND it is in an uptrend (the lab's trend stage 2). In 2017-2026 and 2005-2016 this beat the plain
"BUY at 65+" book in all 16 start weeks, mostly by holding more cash in weak markets. The score itself
is unchanged. Pure module: no Streamlit.
"""
from __future__ import annotations

import math
from typing import Optional

HIGH_BAR_SCORE = 75


def high_bar_reason(score, stage) -> Optional[str]:
    """None when the stock clears the bar; otherwise a plain-words reason it is not a buy yet."""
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
    return None
