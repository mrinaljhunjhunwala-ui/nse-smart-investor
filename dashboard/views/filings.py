"""Filings tab of Watchlist & Notes: every filing on the owner's stocks the VM job saved, newest first,
with the PDF link, plain facts read from it and (when the VM's Claude login is set up) what it means."""
from __future__ import annotations


def render() -> None:
    import pandas as pd
    import streamlit as st

    from data.filings_log import load

    rows = load()
    st.caption("Filings on your holdings and watchlist, saved by the server every hour in market hours. "
               "Not advice; open the PDF for the full text.")
    if not rows:
        st.info("Nothing saved yet. New filings appear here after the server's hourly check.")
        return
    stocks = sorted({r.get("symbol", "") for r in rows})
    pick = st.multiselect("Stock", stocks, key="filings_pick")
    shown = [r for r in rows if not pick or r.get("symbol") in pick]
    df = pd.DataFrame([{
        "When": str(r.get("when", ""))[:16].replace("T", " "), "Stock": r.get("symbol", ""),
        "Filing": r.get("category", ""),
        "What it means": r.get("summary") or "; ".join(r.get("facts") or []) or r.get("detail", ""),
        "PDF": r.get("url", "") or None} for r in shown])
    st.dataframe(df, hide_index=True, use_container_width=True,
                 column_config={"PDF": st.column_config.LinkColumn("PDF", display_text="open")})
