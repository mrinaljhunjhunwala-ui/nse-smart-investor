"""Lab — Paper Trades: practice trades stored in the lab's own records."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import streamlit as st  # noqa: E402

from lab_app import common as c  # noqa: E402

c.boot("Paper Trades (lab)")
import trade_store as store  # noqa: E402

ACCOUNT = "Lab"
with st.form("lab_open"):
    a, b, d = st.columns(3)
    ticker = a.text_input("Stock (e.g. TCS.NS)")
    price = b.number_input("Entry price ₹", min_value=0.0, step=0.05)
    qty = d.number_input("Quantity", min_value=0, step=1)
    e, f = st.columns(2)
    sl = e.number_input("Stop loss ₹", min_value=0.0, step=0.05)
    tp = f.number_input("Target ₹", min_value=0.0, step=0.05)
    if st.form_submit_button("Open paper trade"):
        try:
            store.open_trade(ticker.strip().upper(), price, int(qty), sl, tp,
                             reason="lab", account=ACCOUNT, strategy="Lab score")
            st.success("Paper trade opened.")
        except Exception as ex:
            st.error(f"Could not open trade: {ex}")
try:
    open_df = store.fetch_open(ACCOUNT)
except Exception as ex:
    open_df = None
    st.warning(f"Lab trade records unavailable: {type(ex).__name__}")
if open_df is not None:
    if open_df.empty:
        st.caption("No open lab paper trades.")
    else:
        st.dataframe(open_df, hide_index=True, use_container_width=True)
        tid = st.selectbox("Close trade id", open_df["id"].tolist())
        px = st.number_input("Exit price ₹", min_value=0.0, step=0.05, key="exit_px")
        if st.button("Close trade") and px > 0:
            store.close_trade(int(tid), px)
            st.rerun()
