"""Lab — Tomorrow's Watchlist: four buckets from analysis.lab.watchlist_rules."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import streamlit as st  # noqa: E402

from lab_app import common as c  # noqa: E402

c.boot("Tomorrow's Watchlist (lab)")
scan = c.lab_scan()
if scan["error"]:
    st.warning(scan["error"])
    st.stop()
TABS = {"breakout": "Breakout", "breakdown": "Breakdown risk",
        "bounce_watch": "Bounce watch", "top_warning": "Top warning"}
for tab, key in zip(st.tabs(list(TABS.values())), TABS):
    with tab:
        items = [(r, b) for r in scan["rows"] for b in r["buckets"] if b.get("bucket") == key]
        if not items:
            st.caption("Nothing in this bucket today.")
        for r, b in items:
            st.markdown(f"**{r['ticker'].replace('.NS', '')}** ({r['score'].get('total')}/100) "
                        f"— {b.get('reason', '')}")
