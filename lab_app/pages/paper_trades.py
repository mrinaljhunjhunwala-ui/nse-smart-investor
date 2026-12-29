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
from trading import limit_orders as lim  # noqa: E402

ACCOUNT = "Lab"
MAIN_CHOICE = "Main account (main rule, old quick-trades, your picks)"
GUIDE = ("**What this page shows:** pretend trades only, no real money. Open = still holding. Closed = already "
         "sold.\n"
         "- **This page opens on the Lab's main paper account.** It buys once a week, after the week's last "
         "close.\n"
         "- **The other practice books** (one trading idea each, ₹10 lakh of paper money) are compared on the "
         "**Experiments** page. Pick one under **Practice book** below to see its trades here too.\n"
         "- **To add your own pick:** press **📝 Paper trade this** on Top Picks or Tomorrow's Watchlist, "
         "or use **Add a trade by hand** at the bottom of this page.")
st.info(GUIDE)
try:
    from analysis.lab.books import BOOKS as _BOOKS
except Exception:   # lab engine missing: the main account only
    _BOOKS = ()
_OTHER = {b.name: b for b in _BOOKS if b.account != ACCOUNT}
choice = st.selectbox("Practice book", [MAIN_CHOICE, *_OTHER], key="lab_pt_book")
book = _OTHER.get(choice)
HOW = ("**Since 14 Dec 2026 this account trades the rule that won the 13 Dec face-off:** once a week it buys "
       "up to 10 Nifty 500 stocks with a lab score of 85+ in an uptrend, and holds each until the score "
       "fades below 40, the trend turns down, the price falls 15% below the buy price, or 120 sessions "
       "pass. Trades bought before then keep their old quick-trade exits until they close. The Experiments "
       "page compares both rules side by side.\n\n" + ui.AUTO_NOTE + " Trades marked Auto were placed by "
       "the daily job.")
lim.process()   # fill waiting orders before the trades are read
try:
    df = store.load_by_account(book.account if book else ACCOUNT)
    if book is not None and not df.empty:
        df = df[df["strategy"] == book.strategy]
except Exception as ex:
    df = None
    st.warning(f"Lab trade records unavailable: {type(ex).__name__}")


if df is not None:
    if df.empty:
        ui.how_it_works(book.about if book else HOW)
        st.info("No lab paper trades yet. The daily job will place them on its own.")
    else:
        closed = df[df["status"] == "CLOSED"]
        opened = df[df["status"] == "OPEN"]
        scan = c.saved_scan() or {}   # the evening job's last closing prices (no live scan here)
        prices = {r["ticker"]: float(r["price"]) for r in scan.get("rows") or [] if r.get("price")}
        done = [ui.net_result(t["price"], t["exit_price"], t["quantity"])[0] for t in closed.to_dict("records")]
        done = [x for x in done if x is not None]
        live = [ui.net_result(t["price"], ui.price_now(t, prices, scan.get("as_of")), t["quantity"])[0]
                for t in opened.to_dict("records")]
        live = [x for x in live if x is not None]
        win = f"{sum(x > 0 for x in done) / len(done) * 100:.0f}%" if done else "—"
        ui.strip([("Open", len(opened), "trades now"),
                  ("Open P&L", ui.signed(sum(live) if live else None, "₹{:+,.0f}"),
                   f"{len(live)} of {len(opened)} priced, after charges"),
                  ("Closed", len(closed), "trades so far"),
                  ("Win rate", win, "closed trades that made money"),
                  ("Closed P&L", ui.signed(sum(done), "₹{:+,.0f}"), "after charges, before tax")])
        ui.how_it_works(book.about if book else HOW)
        t_open, t_closed = st.tabs([f"Open ({len(opened)})", f"Closed ({len(closed)})"])
        with t_open:
            if opened.empty:
                st.caption("No open lab paper trades.")
            else:
                ui.open_trades(opened, prices, scan.get("as_of"), c.today_ist())
        with t_closed:
            if closed.empty:
                st.caption("No closed lab paper trades yet.")
            else:
                ui.closed_trades(closed)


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


for o in lim.pending(ACCOUNT):
    left, right = st.columns([5, 1])
    left.caption(f"⏳ Waiting: {ui.name(o['ticker'])} ×{o['qty']}, buys only at ₹{o['limit']:,.2f} or lower "
                 f"on {o['day']}. Not bought yet.")
    if right.button("Cancel", key=f"lim_{o['id']}"):
        lim.cancel(o["id"])
        st.rerun()
for o in lim.lapsed(ACCOUNT)[-3:]:
    st.caption(f"✖️ Not bought: {ui.name(o['ticker'])} on {o['day']}, {o['why']}.")

queued = _queued()
if queued:
    ui.section("Buying at the next open", f"{len(queued)} orders")
    st.dataframe(pd.DataFrame(queued), hide_index=True, use_container_width=True)
    st.caption("The stop is set 15% under the price each order fills at. The evening job records the fill.")

with st.expander("Add a trade by hand"):
    with st.form("lab_open"):
        a, b, d = st.columns(3)
        ticker = a.text_input("Stock (e.g. TCS.NS)")
        price = b.number_input("Your price ₹ (0 = current price)", min_value=0.0, step=0.05)
        qty = d.number_input("Quantity", min_value=0, step=1)
        e, f = st.columns(2)
        sl = e.number_input("Stop loss ₹", min_value=0.0, step=0.05)
        tp = f.number_input("Target ₹ (optional)", min_value=0.0, step=0.05)
        st.caption("Nothing is bought until the stock is at your price or lower.")
        if st.form_submit_button("Open paper trade"):
            try:
                t = ticker.strip().upper()
                res = lim.submit(t, int(qty), ACCOUNT, price or None, lambda p: (sl or None, tp or None),
                                 reason="lab", strategy="Lab score")
                if res["status"] == "filled":
                    st.success(f"Bought at ₹{res['price']:,.2f}.")
                else:
                    st.success(f"Waiting order: buys only at ₹{res['price']:,.2f} or lower on "
                               f"{res['day']:%d %b}. Not bought yet.")
            except Exception as ex:
                st.error(f"Could not open trade: {ex}")
    try:
        open_df = store.fetch_open(ACCOUNT)
    except Exception:
        open_df = None
    if open_df is not None and not open_df.empty:
        labels = {int(t["id"]): f"{ui.name(t['ticker'])} · {int(t['quantity'])} shares at ₹{float(t['price']):,.2f}"
                  for t in open_df.to_dict("records")}
        tid = st.selectbox("Trade to close", list(labels), format_func=labels.get)
        px = st.number_input("Exit price ₹", min_value=0.0, step=0.05, key="exit_px")
        if st.button("Close trade") and px > 0:
            store.close_trade(int(tid), px)
            st.rerun()
st.caption(ui.DISCLAIMER)
