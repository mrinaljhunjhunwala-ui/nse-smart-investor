"""Lab — Tomorrow's Watchlist: the buckets from analysis.lab.watchlist_rules."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import streamlit as st  # noqa: E402

from dashboard.shared.ui_components import chip_pill  # noqa: E402
from lab_app import common as c  # noqa: E402
from lab_app import ui  # noqa: E402

c.enable_lab_storage()
scan = c.lab_scan()
c.boot("Tomorrow's", "Watchlist", c.scan_line(scan))
if scan["error"]:
    st.warning(scan["error"])
    st.stop()
# bucket -> (tab label, chip tone, one plain line on the rule behind it)
TABS = {
    "breakout": ("Breakout", "good", "Lab breakout = closed above its 20-day or 52-week high today, in an uptrend, "
                 "near the day's high, on about 1.5× normal volume. The main app's list differs: it shows stocks "
                 "already above their 20-day high, ranked by its own score."),
    "breakdown": ("Breakdown risk", "bad", "Lab breakdown = rated AVOID / SELL and either closed below its 10-day "
                  "low on 1.2× normal volume, or sits in a downtrend (stage 4). A warning, not a buy."),
}
st.caption("**How to read this page:** green tag = breakout (a bullish idea) · red tag = breakdown risk "
            "(a warning, not a buy) · the coloured pill is the lab action · 🟢 good news / 🔴 bad news from the "
            "evening news reader (information only) · 📒 = in the Lab account now · 🌅 = a paper order that "
            "fills at the next 09:15 open.")
items = {k: [(r, b) for r in scan["rows"] for b in r["buckets"] if b.get("bucket") == k] for k in TABS}
ui.strip([(label, len(items[k]), "stocks tonight") for k, (label, _, _) in TABS.items()])


def _marks() -> tuple[set, set]:
    """(held in the Lab account, ordered for the next open) — tickers; empty sets if storage is down."""
    held, queued = set(), set()
    try:
        import trade_store as store
        from analysis.lab import books as B
        df = store.fetch_open(B.MAIN.account)
        held = set(df["ticker"]) if df is not None and not df.empty else set()
        for b in B.BOOKS:
            if b.account == B.MAIN.account:
                queued |= {o.get("ticker") for o in store.kv_get(b.orders_key, [], user_id=c.SCAN_USER) or []}
    except Exception:
        pass
    return held, queued


try:   # information-only news marks; the lab engine may be missing (smoke tests)
    from analysis.lab import hints
    news = c.main_news()
except Exception:
    hints, news = None, []
held, queued = _marks()
for tab, (key, (label, tone, rule)) in zip(st.tabs([f"{v[0]} ({len(items[k])})" for k, v in TABS.items()]),
                                           TABS.items()):
    with tab:
        st.caption(rule)
        if not items[key]:
            st.info(f"Nothing in {label} today. That is normal: the lab only lists clear cases.")
        for r, b in items[key]:
            s, t = r["score"], r["ticker"]
            marks = [chip_pill(ui.esc(label.upper()), tone)]
            nb = hints.news_badge(news, t, c.today_ist()) if hints else None
            if nb:
                marks.append(f"{nb[0]} {ui.esc(nb[1] or ('bad news' if nb[0] == '🔴' else 'good news'))}")
            if t in held:
                marks.append("📒 in the Lab account")
            if t in queued:
                marks.append("🌅 ordered for the next open")
            ui.card(ui.name(t), s.get("total"), b.get("reason", ""), s.get("action"), r.get("price"),
                    note=" · ".join(marks))
st.caption(ui.DISCLAIMER)
