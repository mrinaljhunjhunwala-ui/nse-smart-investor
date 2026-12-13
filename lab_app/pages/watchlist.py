"""Lab — Tomorrow's Watchlist: the buckets from analysis.lab.watchlist_rules.

Next-day study (13 Dec 2026, NEXT_DAY_WATCHLIST_2026-12): no rule beat the average stock over the next 1-3
sessions after charges, so the page says so, shows the best-evidence list (dip in a strong stock) first as
experimental, and puts each group's past next-day odds on every card. The 'Tomorrow's dip list' book paper-trades
the dip list live (Experiments page).
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import streamlit as st  # noqa: E402

from dashboard.shared.ui_components import chip_pill  # noqa: E402
from lab_app import common as c  # noqa: E402
from lab_app import ui  # noqa: E402
from lab_app import trade  # noqa: E402

c.enable_lab_storage()
scan = c.lab_scan()
c.boot("Tomorrow's", "Watchlist", c.scan_line(scan))
if scan["error"]:
    st.warning(scan["error"])
    st.stop()
trade.show_message()
_, rules = c.lab_modules()
odds_line = getattr(rules, "odds_line", None)
MIN_DIP = getattr(rules, "DIP_MIN_SCORE", 70)
VERDICT = ("**Tested on 9 years of past prices:** no rule picks stocks that reliably beat the average stock "
           "tomorrow once charges are paid. The best one-day lead is a few tenths of a percent, and one buy and sell "
           "costs about 0.3%. The first tab had the best evidence, so it is shown as experimental and a paper book "
           "('Tomorrow's dip list' on Experiments) tests it live.")
# bucket -> (tab label, chip tone, one plain line on the rule behind it)
TABS = {
    "dip": ("Dip in a strong stock", "neutral",
            f"Experimental. Dip = lab score {MIN_DIP}+, in an uptrend, after a sharp 2-day fall (2-day RSI under "
            "10); best lab score first. In 2017-2026 and again in 2005-2016 these did a little better than the "
            "average stock over the next few days, but by about what charges cost, so not proven to make money."),
    "breakout": ("Breakout", "good", "Lab breakout = closed above its 20-day or 52-week high today, in an uptrend, "
                 "near the day's high, on about 1.5× normal volume. The main app's list differs: it shows stocks "
                 "already above their 20-day high, ranked by its own score. In the past breakouts did slightly "
                 "worse than the average stock over the next 1-3 days; their edge shows over weeks and months, "
                 "so don't expect a jump tomorrow."),
    "breakdown": ("Breakdown risk", "bad", "Lab breakdown = rated AVOID / SELL and either closed below its 10-day "
                  "low on 1.2× normal volume, or sits in a downtrend (stage 4). A warning, not a buy."),
}
st.info(VERDICT)
st.caption("**How to read this page:** grey tag = dip (experimental) · green tag = breakout (a bullish idea) · "
            "red tag = breakdown risk "
            "(a warning, not a buy) · the coloured pill is the lab action · 🟢 good news / 🔴 bad news from the "
            "evening news reader (information only) · 📒 = in the Lab account now · 🌅 = a paper order that "
            "fills at the next 09:15 open · the last line on each card = how stocks like it did the next day in the "
            "past (bought at the open, against the average stock that day).")
items = {k: [(r, b) for r in scan["rows"] for b in r["buckets"] if b.get("bucket") == k] for k in TABS}
items["dip"] = sorted([(r, b) for r, b in items["dip"] if float(r["score"].get("total") or 0) >= MIN_DIP],
                      key=lambda rb: (float(rb[0]["score"].get("total") or 0), -(rb[1].get("rsi2") or 0)),
                      reverse=True)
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
            odds = odds_line(key, s.get("total")) if odds_line else None
            ui.card(ui.name(t), s.get("total"), b.get("reason", ""), s.get("action"), r.get("price"),
                    note=" · ".join(marks) + (f"<br>{ui.esc(odds)}" if odds else ""))
            if key != "breakdown":   # a warning, not a buy
                trade.actions(r, f"wl_{key}_{t}")
st.caption(ui.DISCLAIMER)
