"""Lab — Verdict Calibration: how the lab's logged calls did afterwards."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import pandas as pd  # noqa: E402
import streamlit as st  # noqa: E402

from lab_app import common as c  # noqa: E402
from lab_app import ui  # noqa: E402

WL_SOURCE = "lab_tomorrow_watchlist"
c.boot("Verdict Calibration (lab)")
from analysis import verdict_ledger as vl  # noqa: E402

st.caption("Each call is checked 1, 5 and 20 trading days later against Nifty. "
           "Results show as pending until those days have passed.")
if st.button("Update returns for past calls"):
    try:
        vl.backfill_returns()
    except Exception as e:
        st.warning(f"Could not update returns: {type(e).__name__}")
df = vl.load_ledger(source=c.LAB_SOURCE)
err = vl.ledger_error(df)
if err:
    st.warning(f"Lab ledger unavailable: {err}")
    st.stop()
if df.empty:
    st.info("No lab calls logged yet. The lab logs its picks every day on its own.")
    st.stop()


def _table(frame, key, label):
    """Average results per group with plain headers; 'pending' until a horizon is graded."""
    out = []
    for k, g in frame.groupby(key):
        summ = ui.calls_summary(g)
        row = {label: k, "Calls": len(g)}
        for h, s in summ.items():
            row[f"After {h} day{'s' if h > 1 else ''}"] = ui.pct(s.get("ret"))
        hit = summ[5].get("hit")
        row["Hit rate (5 days)"] = "pending" if hit is None else f"{hit:.0f}%"
        out.append(row)
    return pd.DataFrame(out)


summ = ui.calls_summary(df)
st.metric("Calls logged", len(df))
for col, h in zip(st.columns(3), (1, 5, 20)):
    s = summ[h]
    col.metric(f"Average return after {h} day{'s' if h > 1 else ''}", ui.pct(s.get("ret")),
               None if s.get("gap") is None else f"{s['gap']:+.2f} pts vs Nifty",
               help=f"{s['n']} of {len(df)} calls graded so far")
hit = summ[5].get("hit")
st.metric("Hit rate after 5 days (calls that made money)", "pending" if hit is None else f"{hit:.0f}%")

st.subheader("By action")
st.dataframe(_table(df, "verdict", "Action"), hide_index=True, use_container_width=True)

st.subheader("Tomorrow's Watchlist, by bucket")
wl = vl.load_ledger(source=WL_SOURCE)
if vl.ledger_error(wl) or wl.empty:
    st.caption("No Tomorrow's Watchlist calls logged yet.")
else:
    tags = vl.tw_buckets(wl["id"].tolist()) if "id" in wl else {}
    wl = wl.assign(bucket=wl["id"].map(tags).fillna("untagged"))
    st.dataframe(_table(wl, "bucket", "Bucket"), hide_index=True, use_container_width=True)

st.subheader("Recent calls")
cols = {"logged_date": "Date", "ticker": "Stock", "verdict": "Action", "composite_score": "Score",
        "entry_price": "Entry ₹"}
recent = df[[k for k in cols if k in df.columns]].rename(columns=cols)
if "Stock" in recent:
    recent["Stock"] = recent["Stock"].map(ui.name)
for h in (1, 5, 20):
    if f"ret_{h}d" in df:
        recent[f"After {h} days" if h > 1 else "After 1 day"] = df[f"ret_{h}d"].map(ui.pct)
st.dataframe(recent, hide_index=True, use_container_width=True)
st.caption(ui.DISCLAIMER)
