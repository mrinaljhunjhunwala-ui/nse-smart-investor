"""Lab — Top Picks: 100-point lab score with its five parts and reasons."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import pandas as pd  # noqa: E402
import streamlit as st  # noqa: E402

from lab_app import common as c  # noqa: E402
from lab_app import ui  # noqa: E402

c.boot("Top Picks (lab score)")
scan = c.lab_scan()
if scan["error"]:
    st.warning(scan["error"])
    st.stop()
c.scan_note(scan)
picks = [r for r in scan["rows"] if r["score"].get("action") in ("STRONG BUY", "BUY")][:20]
if not picks:
    st.info("No BUY calls from the lab score today.")
    st.stop()
st.markdown(ui.LEGEND)
try:   # information-only hints; the lab engine may be missing (smoke tests)
    from analysis.lab import hints
except Exception:
    hints = None
news = c.main_news() if hints else []
badges = {r["ticker"]: hints.news_badge(news, r["ticker"], c.today_ist()) for r in picks} if hints else {}
if hints:
    holds = {h for r in picks if (h := hints.hold_hint(r["score"].get("total"), r["score"].get("stage")))}
    for h in sorted(holds):
        st.markdown(f"**How long to hold:** {h}")
    st.caption(hints.NEWS_NOTE + ("" if news else " No news ratings saved yet (the evening news reader "
                                                   "runs at 7 pm on weekdays)."))
show_basics = st.toggle("Show company basics (profit, sales, debt, price vs earnings)", value=False,
                        help="Looked up from Yahoo / Screener.in; the first look can take about 30 seconds. "
                             "Shown for information only: the lab score does not use them.")
basics = c.company_basics(tuple(r["ticker"] for r in picks)) if show_basics else {}
recs = []
for r in picks:
    s = r["score"]
    parts = s.get("parts", {})
    b = badges.get(r["ticker"])
    rec = {"Stock": ui.name(r["ticker"]), "News": b[0] if b else "", "Action": ui.action_label(s.get("action")),
           "Score": s.get("total"), "Steady rise": s.get("score3"), "Price ₹": round(r["price"], 2)}
    rec.update({lab: parts.get(k) for k, lab in ui.PARTS})
    rec["Why"] = ui.one_reason(s)
    if show_basics:
        rec["Company basics"] = basics.get(r["ticker"], "No company data")
    recs.append(rec)
bar = st.column_config.ProgressColumn
cfg = {"Score": bar("Score /100", min_value=0, max_value=100, format="%d"),
       "Steady rise": st.column_config.NumberColumn(
           "Steady rise /100", format="%d", help="How evenly it climbed over 6 months, ranked against the other "
                                                 "Nifty 500 stocks (the backup score the lab also tests)")}
cfg.update({lab: bar(lab, min_value=0, max_value=20, format="%d", width="small") for _, lab in ui.PARTS})
st.dataframe(pd.DataFrame(recs), hide_index=True, use_container_width=True, column_config=cfg)
try:   # the five-question card; the lab engine may be missing (smoke tests)
    import trade_store as store
    from analysis.lab import books as B
    from analysis.lab import explain as ex
    from analysis.lab.fundamentals import FUND_KEY
    from analysis.lab.review import REVIEW_KEY
    BOOK = B.MAIN   # the main account's rule: lab score 85+ in stage 2 (BUY / STRONG BUY)
    fund_rows = (store.kv_get(FUND_KEY, {}, user_id=c.SCAN_USER) or {}).get("rows") or {}
    reviews = list((store.kv_get(REVIEW_KEY, {}, user_id=c.SCAN_USER) or {}).values())
except Exception:
    ex = None
st.subheader("Full reasons")
for r in picks:
    s = r["score"]
    with st.expander(f"{ui.name(r['ticker'])} — {s.get('action')} · {s.get('total')}/100"):
        parts = s.get("parts", {})
        st.caption(" · ".join(f"{lab} {parts.get(k, '—')}/20" for k, lab in ui.PARTS))
        if show_basics:
            st.caption("Company basics: " + basics.get(r["ticker"], "No company data"))
        b = badges.get(r["ticker"])
        if b:
            st.markdown(f"{b[0]} **{'Think twice: bad news' if b[0] == '🔴' else 'Good news'}:** "
                        f"{b[1] or 'no detail saved'} (information only, the score does not use it)")
        for reason in s.get("reasons", []) or ["No reason recorded."]:
            st.markdown(f"- {reason}")
        if ex is not None:
            sl, tp = B.levels(BOOK, float(r["price"]), {})
            st.markdown(f"**Explain this call** (if bought at today's close ₹{r['price']:,.2f} by the "
                        f"'{BOOK.name}' book)\n\n"
                        + ex.to_markdown(ex.explain(BOOK, s, float(r["price"]), sl, tp,
                                                    f=fund_rows.get(r["ticker"]),
                                                    falling=scan.get("market_falling"), reviews=reviews)))
st.caption(ui.DISCLAIMER)
# Record the shown calls in the lab ledger once per session (deduped per day anyway).
if not st.session_state.get("_lab_logged"):
    st.session_state["_lab_logged"] = True
    try:
        c.log_lab_calls(picks)
    except Exception:
        pass
