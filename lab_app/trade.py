"""lab_app/trade.py — "📝 Paper trade this" and "🔍 Analyze" on a lab pick.

A paper trade goes into the main Lab account under the "Your picks" book (analysis/lab/books.MINE): the
main account's plan (15% stop; sell when the lab score fades below 40 or the trend turns down; 120 sessions
at the latest), run by the daily job like every other book. While the market is open it buys at the live
price; otherwise it queues an order that fills at the next session's open, exactly like the books' own
orders (scripts/lab_daily.py fills them).
"""
from __future__ import annotations

import datetime as _dt
import json

import streamlit as st

from lab_app import common as c
from lab_app import ui

SLOT = 100_000.0   # one main-account slot: a tenth of its ₹10 lakh
MSG_KEY = "_lab_trade_msg"


def _book():
    from analysis.lab import books as B
    return B.MINE


def _market_open() -> bool:
    try:
        from utils.market_hours import market_status
        return bool(market_status().get("is_open"))
    except Exception:
        return False


def _live_price(ticker: str) -> float | None:
    """One try at a live quote (no retries: this runs while the dialog opens)."""
    try:
        from utils.live_price import get_live_quote
        q = get_live_quote(ticker)
        return float(q["price"]) if isinstance(q, dict) and q.get("price") else None
    except Exception:
        return None


def held_or_queued(ticker: str) -> str | None:
    """Why this stock can't be bought again in the Lab account, or None."""
    import trade_store as store
    book = _book()
    try:
        df = store.fetch_open(book.account)
        if df is not None and not df.empty and ticker in set(df["ticker"]):
            return "already held in the Lab account"
        for key in {b.orders_key for b in _books_in(book.account)}:
            if any(o.get("ticker") == ticker for o in store.kv_get(key, [], user_id=c.SCAN_USER) or []):
                return "already ordered for the next open"
    except Exception:
        return None
    return None


def not_placed_note(ticker: str, why: str) -> str:
    """Plain words for a stock that can't be bought again: what is already there, and that nothing new was saved."""
    import trade_store as store
    name, have = ui.name(ticker), ""
    try:
        df = store.fetch_open(_book().account)
        t = df[df["ticker"] == ticker].iloc[0]
        day = _dt.date.fromisoformat(str(t["timestamp"])[:10])
        have = f" ({int(t['quantity'])} shares bought {day.day} {day:%b} at ₹{float(t['price']):,.2f})"
    except Exception:
        pass
    return (f"Not placed: {name} is {why}{have}. The Lab keeps one holding per stock, so nothing new was "
            "bought or ordered. You can see it in Paper Trades.")


def _books_in(account: str):
    from analysis.lab import books as B
    return [b for b in B.BOOKS if b.account == account]


def place(row: dict, qty: int, price: float, now_open: bool, today: _dt.date | None = None) -> str:
    """Buy now (market open, live price) or queue for the next open. Returns a plain confirmation."""
    import trade_store as store
    from analysis.lab import books as B
    from analysis.verdict_ledger import session_date
    from utils import kv
    # Before 9:15 the last session is yesterday's, so the order still buys this morning.
    book, today = _book(), today or session_date()
    s, t = row["score"], row["ticker"]
    rule = (f"your pick: lab score {float(s.get('total') or 0):.0f}, action {s.get('action')}, "
            + ("stage 2 uptrend" if s.get("stage") == 2 else f"stage {s.get('stage')}"))
    plan = {"qty": int(qty), "ref_close": round(price, 2), "slot_rs": round(SLOT),
            "how": f"Your choice: {qty} shares × ₹{price:,.2f} = about ₹{qty * price:,.0f} "
                   f"(one main-account slot is about ₹{SLOT:,.0f})"}
    why = dict(B.entry_why(book, row, rule, plan, None, bool(c.lab_scan().get("market_falling")), today), by="you")
    if now_open:
        sl = round(price * (1 - book.stop_pct), 2)
        why = dict(why, filled={"date": today.isoformat(), "price": round(price, 2)},
                   sizing=dict(plan, sl=sl, tp=None))
        stamp = _dt.datetime.now(c.IST).strftime("%Y-%m-%dT%H:%M:%S")
        store.open_trade(t, round(price, 2), int(qty), sl, None, reason="Auto: " + json.dumps(why, default=str),
                         account=book.account, strategy=book.strategy, timestamp=stamp)
        return f"Bought {qty} {ui.name(t)} at ₹{price:,.2f} (paper). Stop ₹{sl:,.2f}; the lab runs the exits."
    order = {"ticker": t, "logged_date": today.isoformat(), "ref_close": round(price, 2), "qty": int(qty),
             "sl": None, "tp": None, "reason": f"Your pick (score {s.get('total')}, stage {s.get('stage')})",
             "why": json.loads(json.dumps(why, default=str))}
    try:   # added to whatever is there now: the evening job may be filling other orders
        kv.update(book.orders_key, lambda now: [*(now or []), order], user_id=c.SCAN_USER)
    except Exception as e:
        raise RuntimeError("the order could not be saved") from e
    return (f"Ordered {qty} {ui.name(t)} for the next session's open (paper). The stop is set 15% under "
            "the price it fills at; the lab runs the exits.")


@st.dialog("📝 Paper trade", width="large")
def _dialog(row: dict) -> None:
    from dashboard.shared.ui_components import kv_list, stock_head
    book, s, t = _book(), row["score"], row["ticker"]
    now_open = _market_open()
    live = _live_price(t) if now_open else None
    price = live or float(row["price"])
    trend = "in an uptrend" if s.get("stage") == 2 else f"stage {s.get('stage')}"
    tags = [str(s.get("action") or ""), trend, f"score {float(s.get('total') or 0):.0f}"]
    st.markdown(stock_head(ui.name(t), "Lab main account · your pick", tags, price), unsafe_allow_html=True)
    warn = held_or_queued(t)
    if warn:   # said first, with no form: a greyed button under it looked broken (DIVISLAB, 30 Dec 2026)
        st.warning(not_placed_note(t, warn))
        return
    if now_open and live:
        st.caption(f"Market open: buys now at the live price ₹{live:,.2f}.")
    elif now_open:
        st.caption(f"Market open, but no live price right now: buys at the last close ₹{price:,.2f}.")
    else:
        st.caption(f"Market closed: this becomes an order that buys at the next session's opening price, the "
                   f"same way the main account buys. ₹{price:,.2f} is the last close.")
    qty = int(st.number_input("Shares", min_value=1, value=max(1, int(SLOT // price)), step=1,
                              help=f"Starts at one main-account slot, about ₹{SLOT:,.0f}."))
    sl = price * (1 - book.stop_pct)
    try:
        from analysis.lab import hints
        hold = hints.hold_hint(s.get("total"), s.get("stage"))
    except Exception:
        hold = None
    st.markdown(kv_list([("Cost", f"₹{qty * price:,.0f}"),
                         ("Stop (15% below)", f"₹{sl:,.2f}" + ("" if now_open else " (from the fill price)")),
                         ("Sell when", "lab score below 40, or trend turns down (stage 4)"),
                         ("Checked", "every evening by the lab, automatically"),
                         ("At the latest", "120 sessions, about 6 months")],
                        note=ui.esc(hold) if hold else ""), unsafe_allow_html=True)
    if float(s.get("total") or 0) < 40 or s.get("stage") == 4:
        st.warning("The lab would sell this at its next evening check (score under 40 or a downtrend).")
    if st.button("Confirm paper trade", type="primary", use_container_width=True):
        try:
            st.session_state[MSG_KEY] = place(row, qty, price, now_open)
        except Exception as e:
            st.error(f"Could not place it: {e}")
            return
        st.rerun()
    st.caption(ui.DISCLAIMER)


def actions(row: dict, key: str, analyze: bool = True) -> None:
    """The two buttons under a pick: 📝 Paper trade this · 🔍 Analyze."""
    with st.container(horizontal=True):
        if st.button("📝 Paper trade this", key=f"pt_{key}", width="content"):
            _dialog(row)
        if analyze and st.button("🔍 Analyze", key=f"an_{key}", width="content"):
            open_analyze(row["ticker"])


def open_analyze(ticker: str) -> None:
    st.session_state[c.ANALYZE_KEY] = ticker
    st.switch_page("pages/analyze.py")


def show_message() -> None:
    """The confirmation from the last paper trade (the dialog closes on rerun)."""
    msg = st.session_state.pop(MSG_KEY, None)
    if msg:
        st.success(msg, icon="✅")
