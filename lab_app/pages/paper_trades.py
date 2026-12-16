"""Lab — Paper Trades: practice trades stored in the lab's own records."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import pandas as pd  # noqa: E402
import streamlit as st  # noqa: E402

from lab_app import common as c  # noqa: E402
from lab_app import ui  # noqa: E402

c.boot("Paper", "Trades", f"{c.today()} · the lab's paper accounts, after charges, before tax")
import trade_store as store  # noqa: E402

ACCOUNT = "Lab"
MAIN_CHOICE = "Main account (main rule, old quick-trades, your picks)"
GUIDE = ("**What's here, and where to find the rest**\n"
         "- **This page opens on the Lab's main paper account.** Its main rule buys only once a week, after "
         "the week's last close, so its first buys come after Fri 18 Dec 2026. Until then you mostly see the "
         "old quick-trade trades, which are winding down.\n"
         "- **The other books** (one trading idea each, ₹10 lakh of paper money) are compared on the "
         "**Experiments** page. Pick one under **Book** below to see its open and closed trades here too.\n"
         "- **To add your own pick:** press **📝 Paper trade this** on Top Picks or Tomorrow's Watchlist, "
         "or use **Add a trade by hand** at the bottom of this page.")
st.info(GUIDE)
try:
    from analysis.lab.books import BOOKS as _BOOKS
except Exception:   # lab engine missing: the main account only
    _BOOKS = ()
_OTHER = {b.name: b for b in _BOOKS if b.account != ACCOUNT}
choice = st.selectbox("Book", [MAIN_CHOICE, *_OTHER], key="lab_pt_book")
book = _OTHER.get(choice)
RULE = {"Lab main: fade15": "Hold till fade + 15% stop", "Lab app auto": "Old quick-trade rule (winding down)",
        "Lab main: your picks": "Your pick: hold till fade + 15% stop"}
HOW = ("**Since 14 Dec 2026 this account trades the rule that won the 13 Dec face-off:** once a week it buys "
       "up to 10 Nifty 500 stocks with a lab score of 85+ in an uptrend, and holds each until the score "
       "fades below 40, the trend turns down, the price falls 15% below the buy price, or 120 sessions "
       "pass. Trades bought before then keep their old quick-trade exits until they close. The Experiments "
       "page compares both rules side by side.\n\n" + ui.AUTO_NOTE + " Trades marked Auto were placed by "
       "the daily job.")
try:
    df = store.load_by_account(book.account if book else ACCOUNT)
    if book is not None and not df.empty:
        df = df[df["strategy"] == book.strategy]
except Exception as ex:
    df = None
    st.warning(f"Lab trade records unavailable: {type(ex).__name__}")


def _prep(d: pd.DataFrame) -> pd.DataFrame:
    d = d.copy()
    start = pd.to_datetime(d["timestamp"], errors="coerce", utc=True)
    end = pd.to_datetime(d["exit_time"], errors="coerce", utc=True).fillna(pd.Timestamp.now(tz="UTC"))
    d["Days held"] = (end - start).dt.days
    d["Source"] = d["reason"].fillna("").str.startswith("Auto").map({True: "Auto", False: "Hand"})
    if "strategy" in d:
        d.loc[d["strategy"] == "Lab main: your picks", "Source"] = "You"
    d["Stock"] = d["ticker"].map(ui.name)
    d["Rule"] = d["strategy"].map(RULE).fillna(book.name if book else "By hand") if "strategy" in d else "—"
    money = [k for k in ("price", "sl", "tp", "exit_price") if k in d]
    d[money] = d[money].apply(pd.to_numeric, errors="coerce").round(2)
    return d


def _after_charges(d: pd.DataFrame) -> pd.DataFrame:
    """P&L after charges, before tax (owner, 11 Dec 2026); plain P&L if the lab engine is missing."""
    try:
        from analysis.lab.costs import trade_result
    except Exception:
        return d
    if d.empty:
        return d
    r = [trade_result(t["price"], t["exit_price"], int(t["quantity"])) for t in d.to_dict("records")]
    return d.assign(pnl=[x["net"] for x in r], pnl_pct=[x["net_pct"] for x in r])


if df is not None:
    if df.empty:
        ui.how_it_works(book.about if book else HOW)
        st.info("No lab paper trades yet. The daily job will place them on its own.")
    else:
        df = _prep(df)
        closed = _after_charges(df[df["status"] == "CLOSED"])
        opened = df[df["status"] == "OPEN"]
        total = float(closed["pnl"].sum()) if len(closed) else 0.0
        win = f"{(closed['pnl'] > 0).mean() * 100:.0f}%" if len(closed) else "no closed trades yet"
        ui.strip([("Open", len(opened), "trades now"), ("Closed", len(closed), "trades so far"),
                  ("Win rate", win, "closed trades that made money"),
                  ("Total P&L", ui.signed(total, "₹{:+,.0f}"), "closed, after charges, before tax")])
        ui.how_it_works(book.about if book else HOW)
        base = {"Stock": "Stock", "Source": "Source", "Rule": "Rule", "price": "Entry ₹", "sl": "Stop ₹",
                "tp": "Target ₹", "quantity": "Qty", "Days held": "Days held"}
        t_open, t_closed = st.tabs([f"Open ({len(opened)})", f"Closed ({len(closed)})"])
        with t_open:
            if opened.empty:
                st.caption("No open lab paper trades.")
            else:
                st.dataframe(opened[list(base)].rename(columns=base), hide_index=True,
                             use_container_width=True)
        with t_closed:
            if closed.empty:
                st.caption("No closed lab paper trades yet.")
            else:
                ext = {**base, "exit_price": "Exit ₹", "pnl": "P&L ₹ (after charges)", "pnl_pct": "P&L %",
                       "exit_reason": "Why it closed"}
                st.dataframe(closed[list(ext)].rename(columns=ext), hide_index=True,
                             use_container_width=True)


def _queued() -> list:
    """Orders that fill at the next session's open: the main account's and your picks'."""
    try:
        from analysis.lab import books as B
    except Exception:
        return []
    out = []
    for b in (B.MAIN, B.MINE):
        try:
            orders = store.kv_get(b.orders_key, [], user_id=c.SCAN_USER) or []
        except Exception:
            continue
        out += [{"Stock": ui.name(o.get("ticker")), "For": "You" if b is B.MINE else "Main account",
                 "Ordered after": c.short_day(o.get("logged_date"), "—"), "Last close ₹": o.get("ref_close"),
                 "Qty": o.get("qty")} for o in orders]
    return out


queued = _queued()
if queued:
    ui.section("Buying at the next open", f"{len(queued)} orders")
    st.dataframe(pd.DataFrame(queued), hide_index=True, use_container_width=True)
    st.caption("The stop is set 15% under the price each order fills at. The evening job records the fill.")

with st.expander("Add a trade by hand"):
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
    except Exception:
        open_df = None
    if open_df is not None and not open_df.empty:
        tid = st.selectbox("Close trade id", open_df["id"].tolist())
        px = st.number_input("Exit price ₹", min_value=0.0, step=0.05, key="exit_px")
        if st.button("Close trade") and px > 0:
            store.close_trade(int(tid), px)
            st.rerun()
st.caption(ui.DISCLAIMER)
