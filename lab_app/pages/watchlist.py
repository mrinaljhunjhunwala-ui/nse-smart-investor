"""Lab — Tomorrow's Watchlist: four buckets from analysis.lab.watchlist_rules."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import streamlit as st  # noqa: E402

from lab_app import common as c  # noqa: E402
from lab_app import ui  # noqa: E402

c.enable_lab_storage()
scan = c.lab_scan()
c.boot("Tomorrow's", "Watchlist", c.scan_line(scan))
if scan["error"]:
    st.warning(scan["error"])
    st.stop()
TABS = {
    "breakout": ("Breakout", "Stocks pushing through a recent high on strong buying. A higher score "
                 "means a cleaner setup."),
    "breakdown": ("Breakdown risk", "Stocks close to falling through a support level. Read it as a "
                  "warning to avoid or be careful, not as a buy."),
}
items = {k: [(r, b) for r in scan["rows"] for b in r["buckets"] if b.get("bucket") == k] for k in TABS}
ui.strip([(label, len(items[k]), "stocks tonight") for k, (label, _) in TABS.items()])
ui.how_it_works("\n\n".join(f"**{label}:** {blurb}" for label, blurb in TABS.values()) + "\n\n" + ui.AUTO_NOTE)
for tab, (key, (label, _)) in zip(st.tabs([f"{v[0]} ({len(items[k])})" for k, v in TABS.items()]), TABS.items()):
    with tab:
        if not items[key]:
            st.info(f"Nothing in {label} today. That is normal: the lab only lists clear cases.")
        for r, b in items[key]:
            s = r["score"]
            ui.card(ui.name(r["ticker"]), s.get("total"), b.get("reason", ""), s.get("action"), r.get("price"))
st.caption(ui.DISCLAIMER)
