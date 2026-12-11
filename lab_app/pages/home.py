"""Lab — Today: plain-English summary of what the lab picked."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import streamlit as st  # noqa: E402

from lab_app import common as c  # noqa: E402
from lab_app import ui  # noqa: E402

c.boot(f"Today — {c.today()}")
scan = c.lab_scan()
if scan["error"]:
    st.warning(scan["error"])
    st.stop()
c.scan_note(scan)
rows = scan["rows"]
acts = [r["score"].get("action") for r in rows]
n_buy = acts.count("STRONG BUY") + acts.count("BUY")

n_open = None
try:
    import trade_store as store
    n_open = len(store.fetch_open("Lab"))
except Exception:
    pass
result = "still pending (results fill in after 1, 5 and 20 days)"
try:
    from analysis import verdict_ledger as vl
    s5 = ui.calls_summary(vl.load_ledger(source=c.LAB_SOURCE))[5]
    if s5.get("gap") is not None:
        word = "ahead of" if s5["gap"] >= 0 else "behind"
        result = f"after 5 days its picks averaged {s5['ret']:+.2f}%, {abs(s5['gap']):.2f} points {word} Nifty"
except Exception:
    pass
open_txt = "—" if n_open is None else n_open
st.markdown(f"**Lab picked {n_buy} stocks to buy today; {open_txt} paper trades are open; "
            f"lab results so far vs Nifty: {result}.**")
st.caption(ui.AUTO_NOTE)
try:
    st.page_link("pages/experiments.py", label="Experiments: how each ghost-trading book is doing", icon="🧫")
except Exception:   # page run standalone (tests) has no nav registry
    st.caption("🧫 Experiments: how each ghost-trading book is doing")

ui.chips([(a, acts.count(a)) for a in ("STRONG BUY", "BUY", "WATCH", "AVOID", "SELL")])
st.subheader("Top 5 today")
if not rows:
    st.info("Nothing scored yet today.")
for r in rows[:5]:
    s = r["score"]
    ui.card(ui.name(r["ticker"]), s.get("total"), ui.one_reason(s), s.get("action"))
st.caption(ui.DISCLAIMER)
