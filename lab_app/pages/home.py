"""Lab — Today: market-wide picture from the lab score."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import streamlit as st  # noqa: E402

from lab_app import common as c  # noqa: E402

c.boot(f"Today — {c.today()}")
scan = c.lab_scan()
if scan["error"]:
    st.warning(scan["error"])
    st.stop()
rows = scan["rows"]
acts = [r["score"].get("action") for r in rows]
for col, a in zip(st.columns(5), ["STRONG BUY", "BUY", "WATCH", "AVOID", "SELL"]):
    col.metric(a, acts.count(a))
st.subheader("Top 5 by lab score")
st.dataframe(c.score_table(rows[:5]), hide_index=True, use_container_width=True)
st.caption("Every call is model output, not a guarantee. Not SEBI-registered advice.")
