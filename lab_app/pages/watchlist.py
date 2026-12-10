"""Lab — Tomorrow's Watchlist: four buckets from analysis.lab.watchlist_rules."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import streamlit as st  # noqa: E402

from lab_app import common as c  # noqa: E402
from lab_app import ui  # noqa: E402

c.boot("Tomorrow's Watchlist (lab)")
scan = c.lab_scan()
if scan["error"]:
    st.warning(scan["error"])
    st.stop()
st.caption(ui.AUTO_NOTE)
TABS = {
    "breakout": ("Breakout", "Stocks pushing through a recent high on strong buying. A higher score "
                 "means a cleaner setup."),
    "breakdown": ("Breakdown risk", "Stocks close to falling through a support level. Read it as a "
                  "warning to avoid or be careful, not as a buy."),
    "bounce_watch": ("Bounce watch", "Stocks that fell a lot and may be turning up. Riskier: wait for "
                     "the bounce to show before trusting it."),
    "top_warning": ("Top warning", "Stocks that rose a lot and show signs of tiring. A possible place "
                    "to take profit rather than buy more."),
}
for tab, (key, (label, blurb)) in zip(st.tabs([v[0] for v in TABS.values()]), TABS.items()):
    with tab:
        st.markdown(f"_{blurb}_")
        items = [(r, b) for r in scan["rows"] for b in r["buckets"] if b.get("bucket") == key]
        if not items:
            st.info(f"Nothing in {label} today. That is normal: the lab only lists clear cases.")
        for r, b in items:
            ui.card(ui.name(r["ticker"]), r["score"].get("total"), b.get("reason", ""))
st.caption(ui.DISCLAIMER)
