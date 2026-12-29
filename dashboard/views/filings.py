"""Filings tab of Watchlist & Notes: every filing on the owner's stocks the VM job saved, newest first,
with the PDF link, plain facts read from it and (when the VM's Claude login is set up) what it means."""
from __future__ import annotations


def render() -> None:
    from dashboard.shared.pin_gate import unlock_inline
    if not unlock_inline("my_portfolio", "Filings on your stocks", "filings", collapsible=False):
        return
    _render_filings()
    _render_news_tracking()


def _render_filings() -> None:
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


def _render_news_tracking() -> None:
    """Evening news ratings (alerts/news_evening.py) and whether good news gave a head start."""
    import pandas as pd
    import streamlit as st

    from analysis.news_rating import EMOJI, head_start
    from data.news_log import load as load_news

    st.markdown("#### Evening news and results: did good news give a head start?")
    news = load_news()
    if not news:
        st.info("Nothing rated yet. The server reads each evening's results and news after the close.")
        return
    st.caption("Each evening the server rates results and news for your stocks, recent high scorers and sharp fallers "
               "🟢 good / ⚪ routine / 🔴 bad. Then it tracks the next morning's opening gap and the "
               "5 and 20 trading days after, against the average stock. A reading of the news, not advice; "
               "it does not change any score.")
    st.dataframe(head_start(news), hide_index=True, use_container_width=True)
    recent = sorted(news, key=lambda r: (r.get("date", ""), r.get("when", "")), reverse=True)[:60]
    st.dataframe(pd.DataFrame([{
        "Day": r.get("date", ""), "Stock": r.get("symbol", ""),
        "Rating": f"{EMOJI.get(r.get('rating'), '')} {r.get('rating', '')}",
        "Why": r.get("reason", ""), "From": r.get("source", ""),
        "Results filed": r.get("results_date") or "",
        "Next open gap %": r.get("gap_pct"), "5 days %": r.get("ret_5d"),
        "Average stock 5 days %": r.get("ew_5d"), "20 days %": r.get("ret_20d"),
        "Average stock 20 days %": r.get("ew_20d"), "Link": r.get("url") or None} for r in recent]),
        hide_index=True, use_container_width=True,
        column_config={"Link": st.column_config.LinkColumn("Link", display_text="open")})
