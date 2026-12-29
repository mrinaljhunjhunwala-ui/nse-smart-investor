"""Lab — Today: the whole lab in one glance (main account vs the average stock, open trades, this week's
picks, news warnings, the practice books' standings)."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import pandas as pd  # noqa: E402
import streamlit as st  # noqa: E402

from lab_app import common as c  # noqa: E402
from lab_app import trade  # noqa: E402
from lab_app import ui  # noqa: E402

c.enable_lab_storage()
scan = c.lab_scan()
c.boot("Lab", "Today", c.scan_line(scan))
st.caption("**What this page shows:** how the lab's pretend money is doing, what it holds, and the stocks it likes "
           "this week. No real money.")
rows = scan.get("rows") or []
if scan["error"]:
    st.warning(scan["error"])
try:   # the books and hints; the lab engine may be missing (smoke tests)
    from analysis.lab import book_stats as bs
    from analysis.lab import books as B
    from analysis.lab import hints
except Exception:
    B = None
if B is None:
    st.info("The lab engine (analysis/lab) is not available here, so there is nothing to sum up yet.")
    st.stop()
import trade_store as store  # noqa: E402
from dashboard.shared.ui_components import signal_table  # noqa: E402

today = c.today_ist()
prices = {r["ticker"]: float(r["price"]) for r in rows if r.get("price")}
try:
    lab_df = store.load_by_account(B.MAIN.account)
    daily = store.kv_get(bs.DAILY_KEY, {}, user_id=c.SCAN_USER) or {}
    queued = store.kv_get(B.MAIN.orders_key, [], user_id=c.SCAN_USER) or []
except Exception as e:
    st.warning(f"Lab records unavailable right now: {type(e).__name__}")
    st.stop()
lab_df = lab_df if lab_df is not None else pd.DataFrame()


def _book_trades(book):
    if lab_df.empty or book.account != B.MAIN.account:
        try:
            df = store.load_by_account(book.account)
        except Exception:
            return None
    else:
        df = lab_df
    return df if df is None or df.empty else df[df["strategy"] == book.strategy]


standings = [(b, bs.summary(b.key, _book_trades(b), prices, daily, today, scan.get("as_of"))) for b in B.BOOKS]
main = standings[0][1]
n500 = set(c.nifty500())
week = [r for r in rows if float(r["score"].get("total") or 0) >= B.MAIN.min_score and r["score"].get("stage") == 2
        and r["score"].get("action") in B.BUYS and (not n500 or r["ticker"] in n500)][:10]
opened = lab_df[lab_df["status"] == "OPEN"] if not lab_df.empty else lab_df
news = c.main_news()
watch = {t: "you hold it" for t in (opened["ticker"] if len(opened) else [])}
watch.update({r["ticker"]: "this week's pick" for r in week if r["ticker"] not in watch})
red = [(t, why, b[1]) for t, why in watch.items()
       if (b := hints.news_badge(news, t, today)) and b[0] == "🔴"]

from utils.live_price import feed_status  # noqa: E402

st.caption(st.cache_data(ttl=600, show_spinner=False)(feed_status)())

ui.strip([("Main account", ui.signed(main["since_pct"]),
           f"since {c.short_day(main['since'], 'it started')}, after charges"),
          ("Average stock", ui.signed(main["avg_stock_since_pct"]), "same days, Nifty 500"),
          ("Open trades", len(opened), "main account + your picks"),
          ("This week's picks", len(week), "pass the main account's rule"),
          ("News warnings", f'<span class="{"lab-dn" if red else ""}">{len(red)}</span>',
           "🔴 on your trades or picks")])
trade.show_message()

# ── main account vs the average stock ─────────────────────────────────────────
ui.section("Main account vs the average stock", "₹10 lakh = 100 · after charges")
st.caption("Is the lab's picking doing better than buying a bit of every stock? Solid line above dotted = yes so far.")
pts = [(d, v["books"]["main"] / B.CAPITAL * 100, v.get("avg_stock")) for d, v in sorted(daily.items())
       if (v.get("books") or {}).get("main") is not None]
if len(pts) >= 2 and pts[0][2]:
    import plotly.graph_objects as go
    x = pd.to_datetime([p[0] for p in pts])
    fig = go.Figure([go.Scatter(x=x, y=[p[1] for p in pts], name="Main account", line=dict(width=2.5)),
                     go.Scatter(x=x, y=[p[2] / pts[0][2] * 100 if p[2] else None for p in pts],
                                name="Average stock", line=dict(width=1.5, dash="dot"))])
    fig.update_layout(height=240, margin=dict(l=0, r=0, t=8, b=0), legend=dict(orientation="h", y=1.12),
                      yaxis=dict(ticksuffix=""), hovermode="x unified")
    st.plotly_chart(fig, use_container_width=True, config={"displayModeBar": False})
else:
    st.caption("The line fills in once the evening job has run on two trading days with the main account "
               "(it started 14 Dec 2026).")

left, right = st.columns([3, 2], gap="large")
with left:
    ui.section("Open trades", f"{len(opened)} in the main account")
    st.caption("Stocks the pretend account holds now. Stop and selling rule for each: Paper Trades page.")
    if opened.empty:
        st.markdown(ui.empty_state("No open trades yet", "The main account buys after the week's last close. "
                                   "Use 📝 Paper trade this on a pick to add your own."), unsafe_allow_html=True)
    else:
        res = bs.results(opened, prices, scan.get("as_of"))
        who = {B.MAIN.strategy: "Main", B.MINE.strategy: "You", B.CONTROL.strategy: "Old rule"}
        body = [[f"<b>{ui.esc(ui.name(t['ticker']))}</b>", who.get(t["strategy"], "By hand"),
                 c.short_day(t["timestamp"], "—")[4:], f"₹{float(t['price']):,.2f}",
                 f"₹{now:,.2f}" if now else "—", ui.signed(t["net_pct"] if now else None)]
                for t in res.to_dict("records") for now in [ui.price_now(t, prices, scan.get("as_of"))]]
        st.markdown(signal_table([("Stock", "l"), ("For", "l"), ("Bought", "l"), ("Entry", "r"), ("Now", "r"),
                                  ("P&L", "r")], body), unsafe_allow_html=True)
        st.caption("P&L after charges, before tax, at the last scan's prices (— = bought after that scan).")
with right:
    ui.section("Practice books", "since start")
    st.caption("Each tries one trading idea with its own pretend ₹10 lakh. Best first.")
    ranked = sorted(standings, key=lambda x: -x[1]["equity"])
    body = [[ui.esc(b.name.split(":")[0].split("(")[0].strip()), ui.signed(s["since_pct"]), ui.signed(s["month_pct"]),
             s["open"]] for b, s in ranked]
    st.markdown(signal_table([("Book", "l"), ("Since start", "r"), ("This month", "r"), ("Open", "r")], body),
                unsafe_allow_html=True)
    try:
        st.page_link("pages/experiments.py", label="All books and every trade's why", icon="🧫")
    except Exception:   # page run standalone (tests) has no nav registry
        pass

# ── this week's picks ─────────────────────────────────────────────────────────
ui.section("This week's picks", "lab score 85+ · BUY · uptrend · Nifty 500")
st.caption("Stocks that pass the main account's buying rule right now: a high score and in an uptrend (price rising "
           "over the long term).")
if queued:
    st.caption("Queued for the next open by the main account: "
               + ", ".join(f"{ui.name(o['ticker'])} ×{o['qty']}" for o in queued))
if not week:
    st.markdown(ui.empty_state("No stock passes the main account's rule today",
                               "That is normal in a weak market: the account simply holds what it has."),
                unsafe_allow_html=True)
for r in week:
    s = r["score"]
    b = hints.news_badge(news, r["ticker"], today)
    note = f"{b[0]} {ui.esc(b[1] or '')}" if b else ""
    ui.card(ui.name(r["ticker"]), s.get("total"), ui.one_reason(s), s.get("action"), r.get("price"),
            s.get("parts") or {}, note)
    trade.actions(r, f"home_{r['ticker']}")

# ── news warnings ─────────────────────────────────────────────────────────────
ui.section("News warnings", "🔴 bad news in the last 30 days")
st.caption("Bad news about a stock you hold or one of this week's picks. It does not change the score.")
if red:
    for t, why, reason in red:
        st.markdown(f"🔴 **{ui.name(t)}** ({why}): {reason or 'no detail saved'}")
    st.caption(hints.NEWS_NOTE)
else:
    st.caption("No bad news on your open trades or this week's picks. " + ("" if news else
               "(No news ratings saved yet: the evening news reader runs at 7 pm on weekdays.)"))
ui.how_it_works(ui.AUTO_NOTE + "\n\n**Main account:** " + B.MAIN.about + "\n\n**Your picks:** " + B.MINE.about)
st.caption(ui.DISCLAIMER)
