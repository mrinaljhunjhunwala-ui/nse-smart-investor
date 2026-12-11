"""Lab — Top Picks: 100-point lab score with its five parts and reasons."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import pandas as pd  # noqa: E402
import streamlit as st  # noqa: E402

from lab_app import common as c  # noqa: E402
from lab_app import ui  # noqa: E402

c.boot("Top Picks (lab score)")
scan = c.lab_scan()
if scan["error"]:
    st.warning(scan["error"])
    st.stop()
c.scan_note(scan)
picks = [r for r in scan["rows"] if r["score"].get("action") in ("STRONG BUY", "BUY")][:20]
if not picks:
    st.info("No BUY calls from the lab score today.")
    st.stop()
st.markdown(ui.LEGEND)
show_basics = st.toggle("Show company basics (profit, sales, debt, price vs earnings)", value=False,
                        help="Looked up from Yahoo / Screener.in; the first look can take about 30 seconds. "
                             "Shown for information only: the lab score does not use them.")
basics = c.company_basics(tuple(r["ticker"] for r in picks)) if show_basics else {}
recs = []
for r in picks:
    s = r["score"]
    parts = s.get("parts", {})
    rec = {"Stock": ui.name(r["ticker"]), "Action": ui.action_label(s.get("action")),
           "Score": s.get("total"), "Price ₹": round(r["price"], 2)}
    rec.update({lab: parts.get(k) for k, lab in ui.PARTS})
    rec["Why"] = ui.one_reason(s)
    if show_basics:
        rec["Company basics"] = basics.get(r["ticker"], "No company data")
    recs.append(rec)
bar = st.column_config.ProgressColumn
cfg = {"Score": bar("Score /100", min_value=0, max_value=100, format="%d")}
cfg.update({lab: bar(lab, min_value=0, max_value=20, format="%d", width="small") for _, lab in ui.PARTS})
st.dataframe(pd.DataFrame(recs), hide_index=True, use_container_width=True, column_config=cfg)
st.subheader("Full reasons")
for r in picks:
    s = r["score"]
    with st.expander(f"{ui.name(r['ticker'])} — {s.get('action')} · {s.get('total')}/100"):
        parts = s.get("parts", {})
        st.caption(" · ".join(f"{lab} {parts.get(k, '—')}/20" for k, lab in ui.PARTS))
        if show_basics:
            st.caption("Company basics: " + basics.get(r["ticker"], "No company data"))
        for reason in s.get("reasons", []) or ["No reason recorded."]:
            st.markdown(f"- {reason}")
st.caption(ui.DISCLAIMER)
# Record the shown calls in the lab ledger once per session (deduped per day anyway).
if not st.session_state.get("_lab_logged"):
    st.session_state["_lab_logged"] = True
    try:
        c.log_lab_calls(picks)
    except Exception:
        pass
