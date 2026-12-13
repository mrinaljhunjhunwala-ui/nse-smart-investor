"""Lab — Analyze: one stock's lab score, its five parts, stage, how long to hold, news and the Explain card."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import streamlit as st  # noqa: E402

from lab_app import common as c  # noqa: E402
from lab_app import trade  # noqa: E402
from lab_app import ui  # noqa: E402

STAGES = {1: "basing (flat)", 2: "uptrend", 3: "topping out", 4: "downtrend"}

c.enable_lab_storage()
scan = c.lab_scan()
c.boot("Analyze", "Stock", c.scan_line(scan))
if scan["error"]:
    st.warning(scan["error"])
    st.stop()
rows = {r["ticker"]: r for r in scan["rows"]}
if not rows:
    st.info("Nothing scored yet today.")
    st.stop()
order = list(rows)   # best lab score first
want = st.session_state.get(c.ANALYZE_KEY) or st.query_params.get("t")
want = want if want in rows else f"{str(want).upper()}.NS" if f"{str(want).upper()}.NS" in rows else order[0]
PICK = "_lab_analyze_pick"
if st.session_state.get(PICK) != want:   # opened from a 🔍 Analyze button or the jump box
    st.session_state[PICK] = want
t = st.selectbox("Stock", order, key=PICK,
                 on_change=lambda: st.session_state.update({c.ANALYZE_KEY: st.session_state[PICK]}),
                 format_func=lambda x: f"{ui.name(x)} · {float(rows[x]['score'].get('total') or 0):.0f}/100 · "
                                       f"{rows[x]['score'].get('action')}")
st.session_state[c.ANALYZE_KEY] = t
r = rows[t]
s, parts = r["score"], r["score"].get("parts") or {}
try:   # information-only hints and the Explain card; the lab engine may be missing (smoke tests)
    from analysis.lab import books as B
    from analysis.lab import explain as ex
    from analysis.lab import hints
except Exception:
    B = ex = hints = None
badge = hints.news_badge(c.main_news(), t, c.today_ist()) if hints else None
stage = s.get("stage")
main_ok = float(s.get("total") or 0) >= 85 and stage == 2 and s.get("action") in ("STRONG BUY", "BUY")
ui.card(ui.name(t), s.get("total"), ui.one_reason(s), s.get("action"), r.get("price"), parts)
ui.strip([("Lab score", f"{float(s.get('total') or 0):.0f}<small> /100</small>", ui.action_label(s.get("action"))),
          ("Stage", stage if stage is not None else "—", STAGES.get(stage, "not known")),
          ("Steady rise", "—" if s.get("score3") is None else f"{float(s['score3']):.0f}", "Nifty 500 stocks only"),
          ("News", badge[0] if badge else "—", "bad news, last 30 days" if badge and badge[0] == "🔴"
           else "good news tonight" if badge else "nothing rated"),
          ("Main account rule", '<span class="lab-up">passes</span>' if main_ok else "not now",
           "score 85+, BUY, uptrend")])
trade.actions(r, f"analyze_{t}", analyze=False)
if badge:
    st.markdown(f"{badge[0]} **{'Think twice: bad news' if badge[0] == '🔴' else 'Good news'}:** "
                f"{badge[1] or 'no detail saved'} (information only, the score does not use it)")
hold = hints.hold_hint(s.get("total"), stage) if hints else None
if hold:
    ui.section("How long to hold", "past 9 years, after costs")
    st.markdown(hold)
ui.section("Why this score")
for reason in s.get("reasons", []) or ["No reason recorded."]:
    st.markdown(f"- {reason}")
if ex is not None:
    ui.section("Explain this call", "if bought at the last close by the main account")
    import trade_store as store
    from analysis.lab.fundamentals import FUND_KEY
    from analysis.lab.review import REVIEW_KEY
    try:
        fund_rows = (store.kv_get(FUND_KEY, {}, user_id=c.SCAN_USER) or {}).get("rows") or {}
        reviews = list((store.kv_get(REVIEW_KEY, {}, user_id=c.SCAN_USER) or {}).values())
    except Exception:
        fund_rows, reviews = {}, []
    sl, tp = B.levels(B.MAIN, float(r["price"]), {})
    st.markdown(ex.to_markdown(ex.explain(B.MAIN, s, float(r["price"]), sl, tp, f=fund_rows.get(t),
                                          falling=scan.get("market_falling"), reviews=reviews)))
ui.how_it_works(ui.LEGEND + "\n\n**Stages:** " + " · ".join(f"{k} = {v}" for k, v in STAGES.items())
                + "\n\n" + (hints.NEWS_NOTE if hints else ""))
st.caption(ui.DISCLAIMER)
