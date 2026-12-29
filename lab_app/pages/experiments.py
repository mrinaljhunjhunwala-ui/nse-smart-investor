"""Lab — Experiments: the practice-trading books side by side, after charges, before tax."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import pandas as pd  # noqa: E402
import streamlit as st  # noqa: E402

from lab_app import common as c  # noqa: E402
from lab_app import ui  # noqa: E402

c.boot("Lab", "Experiments", f"{c.today()} · one trading idea per book, ₹10 lakh of paper money each, "
                              "after charges, before tax")
st.caption("**What this page shows:** several ways of choosing and selling stocks, each tried with pretend money, "
           "to find out which one actually makes money. No real money.")
try:
    from analysis.lab import book_stats as bs
    from analysis.lab import books as B
    from analysis.lab import costs
    from analysis.lab import explain as ex
    from analysis.lab import review as rv_
except Exception:
    st.warning("The experiments need the lab engine (analysis/lab), which is not available here.")
    st.stop()
import trade_store as store  # noqa: E402

EXPLAINER = f"""
**What is a practice book?** A pretend trading account with ₹10 lakh. Each book follows one fixed set of rules,
written down before any trade happens. Every weekday after the market closes, the lab's computer:
1. scores every NSE stock it follows from 0 to 100,
2. for each book, picks the stocks that book's rules allow and orders them at the next morning's opening price,
3. sells when the book's rules say so (for example a *stop*: sell if the price falls a set amount below
   what was paid; a *target*: sell once it rises a set amount).

No real money moves. Every book gets the same ₹10 lakh, so the books can be compared fairly. The **main
account** (first row) runs the rule that won the 13 Dec 2026 score face-off: 10 Nifty 500 stocks (a tenth
of the book's value each), new buys once a week after the week's last close, and the "trend faded" exit
checked once a week, exactly as in that study. Most other books hold at most 20 stocks at a time (about
₹50,000 each). The three books from the big-winner study copy that
study's rules exactly: they hold 5 or 10 Nifty 500 stocks (the book's value split 5 or 10 ways), buy only
after the close on the first trading day of each month, and check their "trend faded" exit once a week.
Each trade keeps its reasons: open "Why" under a book.

**What the numbers mean**
- **Every profit and loss here is after charges, before tax.** Tax is shown apart as an estimate.
- **Equity**: what the book would be worth if it sold everything at the last close, after charges.
- **Win rate**: the share of finished trades that made money after charges.
- **Avg P&L per trade**: the average finished trade's result after charges.
- **This month**: how much the book grew this calendar month. Your goal is **+{bs.GOAL_MONTH_PCT:.0f}% a month**.
  Ten years of data say a basket of the lab's top 10 picks never had a +30% month (best +23%, average
  +1.8%), so this measures how close each idea gets.
- **Average stock**: what holding every Nifty 500 stock in equal amounts did over the same days. A book
  that cannot beat it is not adding anything.
- **Charges counted**: brokerage (₹20 or 0.1% an order, at least ₹5), STT 0.1% on buy and sell, exchange
  and SEBI fees, stamp duty 0.015% on the buy, GST, and the ₹20 DP charge on each sale (Groww's rates).
  **Estimated tax** (shown apart, not taken off the numbers): 20% short-term capital-gains tax plus 4%
  cess on each winning trade's profit (a losing trade gets no refund in this estimate).

**Review of each finished trade** (shown under each book, worked out from prices):
- **right**: made money after charges and beat the average stock over the same days;
- **lagged**: made money, but less than the average stock;
- **wrong market**: lost, but the average stock fell about as much or more;
- **wrong**: lost, and did worse than the average stock;
- **sold too early**: sold at a stop or target, then within 10 sessions the price went 5%+ above the sale price
  ("pending review" until those 10 sessions have passed);
- **sold too late**: was 10%+ up at its best close, but sold with under +3%.

**The books**
""" + "\n".join(f"- **{b.name}**: {b.about}" for b in B.BOOKS)


def _f(x, fmt="{:+.1f}%", none="—"):
    return none if x is None or pd.isna(x) else fmt.format(x)


def _rs(x):
    return _f(x, "₹{:,.2f}")


def _load(book):
    try:
        df = store.load_by_account(book.account)
    except Exception:
        return None
    return df if df is None or df.empty else df[df["strategy"] == book.strategy]


def _why(t: dict, book) -> str:
    """One trade (a row of book_stats.results): the five-question explanation, then what happened."""
    w = ex.parse_why(t.get("reason"))
    out = [f"**Rule that fired:** {w.get('rule')}" if w
           else f"**Why bought:** {t.get('reason') or 'no reason recorded'}"]
    out.append(ex.to_markdown(ex.explain(book, (w or {}).get("score"), float(t["price"]), t.get("sl"), t.get("tp"),
                                         t.get("quantity"), (w or {}).get("fundamentals"), ex.market_of(w),
                                         reviews.values(), (w or {}).get("study"))))
    if w:
        fl = w.get("filled") or {}
        out.append(f"**Bought** at the open on {fl.get('date')} for {_rs(fl.get('price'))} "
                   f"(ordered after the {w.get('logged')} close). Sizing: {(w.get('sizing') or {}).get('how')}.")
    money = (f"gross {_rs(t['gross'])}, charges {_rs(t['charges'])}, "
             f"**P&L after charges {_rs(t['net'])} ({t['net_pct']:+.2f}%)** "
             f"(estimated tax if sold: {_rs(t['tax'])})")
    if t.get("status") == "CLOSED":
        out.append(f"**Why it closed:** {t.get('exit_reason')} on {str(t.get('exit_time'))[:10]}. {money}.")
        rv = reviews.get(str(t.get("id")))
        out.append(f"**Review:** {rv['text']}" if rv else "**Review:** not reviewed yet (the daily job does it).")
    else:
        out.append(f"**Still open.** If sold at the last close: {money}.")
    return "\n\n".join(out)



today = c.today_ist()
scan = c.saved_scan() or {}
prices = {r["ticker"]: float(r["price"]) for r in scan.get("rows") or [] if r.get("price")}
daily = store.kv_get(bs.DAILY_KEY, {}, user_id=c.SCAN_USER) or {}
reviews = store.kv_get(rv_.REVIEW_KEY, {}, user_id=c.SCAN_USER) or {}
trades = {b.key: _load(b) for b in B.BOOKS}

board, tax_est, board_raw = [], [], []
for b in B.BOOKS:
    s = bs.summary(b.key, trades[b.key], prices, daily, today, scan.get("as_of"))
    board_raw.append((b, s))
    tax_est.append((b.name, s["tax_est"]))
    board.append({"Book": b.name, "Equity ₹": f"{s['equity']:,.0f}", "Open": s["open"], "Closed": s["closed"],
                  "Win rate": _f(s["win_rate"], "{:.0f}%"), "Avg P&L / trade ₹": _f(s["avg_net"], "{:+,.0f}"),
                  "Avg P&L / trade %": _f(s["avg_net_pct"], "{:+.2f}%"), "This month": _f(s["month_pct"]),
                  f"Gap to +{bs.GOAL_MONTH_PCT:.0f}% goal": _f(None if s["month_pct"] is None
                                                            else s["month_pct"] - bs.GOAL_MONTH_PCT),
                  "Average stock this month": _f(s["avg_stock_month_pct"]), "Since start": _f(s["since_pct"]),
                  "Average stock since start": _f(s["avg_stock_since_pct"]),
                  "Per trade vs average stock": _f(s["vs_avg_per_trade"], "{:+.2f}%")})
lead = max(board_raw, key=lambda x: x[1]["equity"]) if board_raw else None
lead = lead if lead and lead[1]["equity"] != B.CAPITAL else None   # all level: nobody leads yet
main_s = board_raw[0][1] if board_raw else {}
ui.strip([("Practice books", len(B.BOOKS), "₹10 lakh of paper money each"),
          ("Main account", ui.signed(main_s.get("since_pct")), "since it started"),
          ("Average stock", ui.signed(main_s.get("avg_stock_since_pct")), "same days, Nifty 500"),
          ("Leader", ui.esc(lead[0].name.split(":")[0].split("(")[0]) if lead else "—",
           f"equity ₹{lead[1]['equity']:,.0f}" if lead else "no book has moved yet"),
          ("Prices as of", c.short_day(scan.get("as_of")), f"goal +{bs.GOAL_MONTH_PCT:.0f}% a month")])
ui.how_it_works(EXPLAINER, "ⓘ How these books work")
ui.section("Leaderboard", "after charges, before tax")
st.caption("One row per practice book. Equity = what its ₹10 lakh is worth now. Compare 'Since start' with "
           "'Average stock since start': higher means the idea is helping.")
st.dataframe(pd.DataFrame(board), hide_index=True, use_container_width=True)
st.caption("All P&L above is after charges, before tax. Estimated tax if each book sold everything now "
           "(not taken off above): " + " · ".join(f"{b} ₹{t:,.0f}" for b, t in tax_est))
if not daily:
    st.caption("Month and 'average stock' columns fill in once the daily job has run with the books.")

ui.section("Trades by practice book", "open a book, then a trade's Why")
st.caption("What each book holds and has sold, with its selling rule written above the open list.")
for tab, b in zip(st.tabs([b.name for b in B.BOOKS]), B.BOOKS):
    with tab:
        st.caption(b.about)
        df = trades[b.key]
        if df is None:
            st.warning("Trade records unavailable right now.")
            continue
        if df.empty:
            st.info("No trades yet. The daily job places this book's orders after the close.")
            continue
        r = bs.results(df, prices, scan.get("as_of"))
        labels = [(reviews.get(str(i)) or {}).get("label") for i in r["id"]]
        done = [x for x in labels if x]
        if done:
            ui.chips([(lab, done.count(lab)) for lab in (*rv_.LABELS, rv_.PENDING) if done.count(lab)])
        st.markdown("**What this suggests:** " + " ".join(rv_.suggest(labels)))
        opened, closed = r[r["status"] == "OPEN"], r[r["status"] == "CLOSED"]
        if len(opened):
            st.markdown(f"##### Open ({len(opened)})")
            ui.open_trades(opened, prices, scan.get("as_of"), today)
        if len(closed):
            st.markdown(f"##### Closed ({len(closed)})")
            ui.closed_trades(closed, reviews)
        for t in r.head(25).to_dict("records"):
            label = f"Why: {ui.name(t['ticker'])}, bought {str(t['timestamp'])[:10]} ({t['status'].lower()})"
            with st.expander(label):
                st.markdown(_why(t, b))
st.caption(f"Charges as of Dec 2026 (analysis/lab/costs.py); tax estimate {costs.TAX_RATE:.1%} on gains, "
           "shown apart. "
           + ui.DISCLAIMER)
