"""Lab — Verdict Calibration: how the lab's logged calls did afterwards."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import pandas as pd  # noqa: E402
import streamlit as st  # noqa: E402

from lab_app import common as c  # noqa: E402
from lab_app import ui  # noqa: E402

WL_SOURCE = "lab_tomorrow_watchlist"
c.boot("Verdict", "Calibration", f"{c.today()} · how the lab's calls did 1, 5 and 20 trading days later")
from analysis import verdict_ledger as vl  # noqa: E402

df = vl.load_ledger(source=c.LAB_SOURCE, limit=1_000_000)   # all of it: "first picked" must be true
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
cells = [("Calls logged", f"{len(df):,}", "lab picks, all days")]
for h in (1, 5, 20):
    s = summ[h]
    gap = "" if s.get("gap") is None else f"{s['gap']:+.2f} pts vs Nifty · "
    cells.append((f"After {h} day{'s' if h > 1 else ''}", ui.signed(s.get("ret"), "{:+.2f}%", "pending"),
                  f"{gap}{s.get('n', 0)} graded"))
hit = summ[5].get("hit")
cells.append(("Hit rate, 5 days", '<span class="lab-pend">pending</span>' if hit is None else f"{hit:.0f}%",
              "calls that made money"))
ui.strip(cells)
ui.how_it_works("Each call is checked 1, 5 and 20 trading days later against Nifty. Results show as "
                "*pending* until those days have passed. The daily job fills the returns in by itself; "
                "the button below only does it now.")
if st.button("Update returns for past calls"):
    try:
        vl.backfill_returns()
    except Exception as e:
        st.warning(f"Could not update returns: {type(e).__name__}")

ui.section("Which picks worked", "one row per stock, best first")
st.caption("How each stock the lab said Buy has moved, 1 and 5 trading days after it was **first** picked. "
           "**Best** is the highest of its 1, 5 and 20-day checks from any day it was picked. Price change only, "
           "before charges; *pending* = not enough days yet.")
worked = ui.per_stock(df)
if worked.empty:
    st.caption("No Buy picks logged yet.")
else:
    body = [[f"<b>{ui.esc(ui.name(r['ticker']))}</b>", f"{r['times']}", c.short_day(r["first"], "—"),
             *(ui.signed(r[k], "{:+.2f}%", "pending") for k in ("ret_1d", "ret_5d", "best"))]
            for r in worked.to_dict("records")]
    with st.container(height=460 if len(body) > 10 else "content"):
        st.markdown(ui.signal_table([("Stock", "l"), ("Times picked", "r"), ("First picked", "l"),
                                     ("After 1 day", "r"), ("After 5 days", "r"), ("Best result", "r")], body),
                    unsafe_allow_html=True)

ui.section("By action")
st.dataframe(_table(df, "verdict", "Action"), hide_index=True, use_container_width=True)

ui.section("Tomorrow's Watchlist, by bucket")
wl = vl.load_ledger(source=WL_SOURCE)
if vl.ledger_error(wl) or wl.empty:
    st.caption("No Tomorrow's Watchlist calls logged yet.")
else:
    tags = vl.tw_buckets(wl["id"].tolist()) if "id" in wl else {}
    wl = wl.assign(bucket=wl["id"].map(tags).fillna("untagged"))
    st.dataframe(_table(wl, "bucket", "Bucket"), hide_index=True, use_container_width=True)

ui.section("Recent calls")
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
