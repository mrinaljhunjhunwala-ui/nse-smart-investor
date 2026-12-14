"""Lab — Tomorrow's Watchlist: the buckets from analysis.lab.watchlist_rules.

Next-day study (13 Dec 2026, NEXT_DAY_WATCHLIST_2026-12): no rule beat the average stock over the next 1-3
sessions after charges, so the page says so, shows the best-evidence list (dip in a strong stock) first as
experimental, and puts each group's past next-day odds on every card. The 'Tomorrow's dip list' book paper-trades
the dip list live (Experiments page).

Same order as the main app's Tomorrow's Watchlist: summary strip, previous picks' follow-through, fresh picks in
tabs, and a Past results tab, judged with the same rules (analysis.tw_scorecard) on the lab's own ledger rows.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import streamlit as st  # noqa: E402

from analysis.tw_scorecard import (  # noqa: E402
    MOVE_BAND, follow_through_rate, prior_picks, row_direction, settle_stats, settled_triples, verdict,
)
from dashboard.shared.cache import _picks_live_prices, get_regime_snapshot, get_tw_ledger  # noqa: E402
from dashboard.shared.ui_components import chip_delta, chip_pill, follow_card, signal_table  # noqa: E402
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
items = {k: [(r, b) for r in scan["rows"] for b in r["buckets"] if b.get("bucket") == k] for k in TABS}
items["dip"] = sorted([(r, b) for r, b in items["dip"] if float(r["score"].get("total") or 0) >= MIN_DIP],
                      key=lambda rb: (float(rb[0]["score"].get("total") or 0), -(rb[1].get("rsi2") or 0)),
                      reverse=True)
WL_SOURCE = "lab_tomorrow_watchlist"
# bucket -> how a past pick reads in Previous picks / Past results ("close" = the strong-close book)
SETUP = {"dip": "dip in a strong stock", "breakout": "breakout", "breakdown": "breakdown risk", "close": "strong close"}
PILL = {"Hit": ("Following through", "good"), "Miss": ("Against setup", "bad"),
        "Flat": ("Flat", "neutral"), "Pending": ("Pending", "neutral")}
FAINT = '<span style="color:var(--faint)">–</span>'


def _num(v):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return None if v != v else v


def _px(v) -> str:
    v = _num(v)
    return f"₹{v:,.2f}" if v is not None else "–"


try:   # one ledger read for the strip, Previous picks and Past results; never fatal (network-blocked smoke)
    from analysis.verdict_ledger import session_date
    ledger = get_tw_ledger(limit=1500, source=WL_SOURCE)
    prior = prior_picks(ledger, session_date().isoformat())
except Exception:
    ledger, prior = None, None
sessions = sorted(prior["logged_date"].unique(), reverse=True) if prior is not None else []
last = sessions[0] if sessions else None
try:
    live = _picks_live_prices(tuple(str(t) for t in prior.loc[prior["logged_date"] == last, "ticker"])) if last else {}
except Exception:
    live = {}


def _judge(r: dict) -> tuple:
    """(direction, move %, basis, verdict): live price for the latest session, else the 5-day then 1-day return."""
    d, move, basis = row_direction(r), None, ""
    entry, now = _num(r.get("entry_price")), _num((live.get(str(r.get("ticker"))) or {}).get("price"))
    if str(r.get("logged_date")) == last and entry and now:
        move, basis = (now / entry - 1.0) * 100.0, "now"
    else:
        for h in ("5d", "1d"):
            if _num(r.get(f"ret_{h}")) is not None:
                move, basis = _num(r.get(f"ret_{h}")), h
                break
    return d, move, basis, verdict(d, move)


def _setup(r: dict, d: int) -> str:
    return SETUP.get(str(r.get("bucket") or "")) or ("bearish setup" if d < 0 else "bullish setup")


def _strip() -> None:
    n_sc = len(scan["rows"])
    n_short = sum(len(v) for v in items.values())
    ft, ft_n, ft_s = follow_through_rate(ledger)
    beat = ft_s.get("beat_rate") if ft is not None else None
    try:
        reg = get_regime_snapshot() or {}
    except Exception:
        reg = {}
    lab = str(reg.get("label") or "unknown")
    tone = {"trend_up": "bull", "trend_down": "bear", "risk_off": "bear", "range": "amber"}.get(lab, "dim")
    conf = str(reg.get("confidence") or "").strip().lower()
    ui.strip([
        ("Scanned", f"{n_sc:,}", "stocks the lab scored"),
        ("Shortlisted", str(n_short), f"{n_short / n_sc * 100:.1f}% made a list" if n_sc else "no scan"),
        ("Split", " · ".join(str(len(items[k])) for k in TABS), "dip · breakout · breakdown"),
        ("5D follow-through", f"{ft:.0f}%" if ft is not None else "–",
         (f"n={ft_n} · ≥{MOVE_BAND:.0f}% with the setup" + (f" · {beat:.0f}% beat Nifty" if beat is not None else ""))
         if ft is not None else f"{ft_n} settled so far, needs 5"),
        ("Regime", f'<span style="color:var(--{tone})">{ui.esc(lab.replace("_", " ").title())}</span>',
         f"{ui.esc(conf)} confidence" if conf else ("live snapshot" if reg else "feed unavailable")),
    ])


def _follow_through() -> None:
    title = "Previous picks · follow-through"
    if not last:
        ui.section(title, "source: lab ledger")
        st.caption("Appears once the lab ledger holds a previous session's picks. The 16:20 job logs every list.")
        return
    rows = prior[prior["logged_date"] == last].to_dict("records")
    counts, cards = {"Hit": 0, "Miss": 0, "Flat": 0, "Pending": 0}, []
    for rank, r in enumerate(rows, start=1):
        d, move, basis, v = _judge(r)
        counts[v] += 1
        if rank > 5:
            continue
        if basis == "now":
            line = ("Now", f"{_px((live.get(str(r.get('ticker'))) or {}).get('price'))} {chip_delta(move)}")
        elif move is not None:
            line = (f"{basis.upper()} ret", chip_delta(move))
        else:
            line = ("Now", '<span style="color:var(--faint)">pending</span>')
        sc = _num(r.get("composite_score"))
        lab, tone = PILL[v]
        cards.append(follow_card(rank, ui.esc(ui.name(r.get("ticker"))),
                                 (f"{sc:.0f}/100 · " if sc is not None else "") + _setup(r, d),
                                 [("Entry", _px(r.get("entry_price"))), line], chip_pill(lab, tone), tone))
    ui.section(title, f"logged {last} · top {len(cards)} by lab score · direction from each pick's list")
    st.markdown(f'<div class="fu-grid">{"".join(cards)}</div>', unsafe_allow_html=True)
    st.caption(f"All {len(rows)} picks from {last}: {counts['Hit']} hit · {counts['Miss']} miss · "
               f"{counts['Flat']} flat" + (f" · {counts['Pending']} pending" if counts["Pending"] else "")
               + f" (±{MOVE_BAND:.0f}% band). Full list and older sessions: 📊 Past results tab below.")


def _past_results() -> None:
    if not sessions:
        st.caption("Appears once the lab ledger holds a previous session's picks. The 16:20 job logs every list.")
        return
    sel = st.selectbox("Session", options=sessions, index=0, key="lab_tw_past_session",
                       help="The session the picks were logged on (priced off that day's close).")
    table, counts = [], {"Hit": 0, "Miss": 0, "Flat": 0, "Pending": 0}
    for i, r in enumerate(prior[prior["logged_date"] == sel].to_dict("records"), start=1):
        d, move, basis, v = _judge(r)
        counts[v] += 1
        sc = _num(r.get("composite_score"))
        rets = [chip_delta(_num(r.get(f"ret_{h}"))) if _num(r.get(f"ret_{h}")) is not None else FAINT
                for h in ("1d", "5d", "20d")]
        now = (f"{_px((live.get(str(r.get('ticker'))) or {}).get('price'))} {chip_delta(move)}"
               if basis == "now" else FAINT)
        table.append([str(i), f"<b>{ui.esc(ui.name(r.get('ticker')))}</b>", _setup(r, d),
                      f"{sc:.0f}" if sc is not None else "–", _px(r.get("entry_price")), now, *rets,
                      chip_pill(v, PILL[v][1])])
    decided = counts["Hit"] + counts["Miss"] + counts["Flat"]
    st.markdown(f"**{sel}** · {sum(counts.values())} picks · {counts['Hit']} hit · {counts['Miss']} miss · "
                f"{counts['Flat']} flat" + (f" · {counts['Pending']} pending" if counts["Pending"] else "")
                + (f" · hit rate {counts['Hit'] / decided * 100:.0f}%" if decided else ""))
    st.markdown(signal_table([("#", "r"), ("Ticker", "l"), ("Setup", "l"), ("Score", "r"), ("Ref", "r"),
                              ("Now", "r"), ("1D", "r"), ("5D", "r"), ("20D", "r"), ("Result", "l")], table),
                unsafe_allow_html=True)
    st.caption(f"Result = move in the setup's direction: Hit ≥ +{MOVE_BAND:.0f}%, Miss ≤ −{MOVE_BAND:.0f}%, Flat in "
               "between. Judged on the live price for the latest session, else the 5-day return, else the 1-day. "
               "Breakdown risk is a down-call; dip, breakout and strong close are up-calls.")
    tot = settle_stats(settled_triples(prior.to_dict("records")), MOVE_BAND)
    ui.section("Scorecard · settled 5-day results", f"{len(sessions)} sessions in the lab ledger")
    if not tot["n"]:
        st.caption("No session has a 5-day result yet; picks settle five sessions after logging.")
        return

    def pct(x) -> str:
        return f"{x:.0f}%" if x is not None else "–"
    m = st.columns(4)
    m[0].metric("Settled picks", f"{tot['n']:,}")
    m[1].metric("Hit rate", pct(tot["hit_rate"]))
    m[2].metric("Beat Nifty", pct(tot["beat_rate"]),
                help="Share of picks that did better than Nifty in the setup's direction over the same 5 days.")
    m[3].metric("Avg vs Nifty", f"{tot['mean_vs_nifty']:+.2f}%" if tot["mean_vs_nifty"] is not None else "–",
                help="Average 5-day move in the setup's direction, minus Nifty's move.")
    per = [(d, settle_stats(settled_triples(prior[prior["logged_date"] == d].to_dict("records")), MOVE_BAND))
           for d in sessions]
    st.markdown(signal_table(
        [("Session", "l"), ("Settled", "r"), ("Hit", "r"), ("Miss", "r"), ("Flat", "r"), ("Hit rate", "r"),
         ("Beat Nifty", "r")],
        [[ui.esc(d), str(x["n"]), str(x["hit"]), str(x["miss"]), str(x["flat"]), pct(x["hit_rate"]),
          pct(x["beat_rate"])] for d, x in per if x["n"]]), unsafe_allow_html=True)


_strip()
st.info(VERDICT)
_follow_through()
ui.section("Fresh picks · next session", "from tonight's lab scan · best lab score first")
st.caption("**How to read this page:** grey tag = dip (experimental) · green tag = breakout (a bullish idea) · "
            "red tag = breakdown risk "
            "(a warning, not a buy) · the coloured pill is the lab action · 🟢 good news / 🔴 bad news from the "
            "evening news reader (information only) · 📒 = in the Lab account now · 🌅 = a paper order that "
            "fills at the next 09:15 open · the last line on each card = how stocks like it did the next day in the "
            "past (bought at the open, against the average stock that day).")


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
tabs = st.tabs([f"{v[0]} ({len(items[k])})" for k, v in TABS.items()] + [f"📊 Past results ({len(sessions)})"])
with tabs[-1]:
    _past_results()
for tab, (key, (label, tone, rule)) in zip(tabs, TABS.items()):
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
