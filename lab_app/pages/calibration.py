"""Lab — Verdict Calibration: how the lab's logged calls did afterwards."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import streamlit as st  # noqa: E402

from lab_app import common as c  # noqa: E402

c.boot("Verdict Calibration (lab)")
from analysis import verdict_ledger as vl  # noqa: E402

if st.button("Update returns for past calls"):
    try:
        vl.backfill_returns()
    except Exception as e:
        st.warning(f"Could not update returns: {type(e).__name__}")
df = vl.load_ledger(source=c.LAB_SOURCE)
err = vl.ledger_error(df)
if err:
    st.warning(f"Lab ledger unavailable: {err}")
elif df.empty:
    st.info("No lab calls logged yet. Open Top Picks to log today's calls.")
else:
    st.metric("Lab calls logged", len(df))
    ret_cols = [col for col in df.columns if col.startswith("ret_")]
    if ret_cols:
        st.subheader("Average return after the call, by action (%)")
        st.dataframe(df.groupby("verdict")[ret_cols].mean().round(2), use_container_width=True)
    show = [col for col in ("logged_date", "ticker", "verdict", "composite_score", "entry_price")
            if col in df.columns] + ret_cols
    st.dataframe(df[show], hide_index=True, use_container_width=True)
