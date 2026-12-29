"""dashboard/shared/picks_ui.py — reason pointers + a Deep Dive panel for each NSE
pick on the Command Centre.

Everything here is offline and driven by the scoring engine's own output:
  • pick_pointers()        — bullet "why" derived from the component-score breakdown
  • render_pick_analysis() — pointers + a Deep Dive expander (plain-English narrative,
                             per-component score bars, and an Open-full-analysis button)
"""
from __future__ import annotations
import html
import streamlit as st

# Composite score = Technical 40 + Momentum 25 + Volume 15 + Sentiment 10 (0-90).
# There is no pattern component (CLAUDE.md rule 2), so there is no Pattern bar.
SCORE_BARS = (("Technical", 40), ("Momentum", 25), ("Volume", 15), ("Sentiment", 10))


def pick_pointers(pick: dict, hold: bool = False) -> list[tuple[str, str]]:
    """Turn the component-score breakdown into human-readable (emoji, text) bullets.

    SH2 · no candlestick "confirmation" bullet. The pattern component was
    removed from the composite score by PATTERN_REMOVAL_MIGRATION (40k-obs
    study, zero-to-negative ranking power); the "Bullish candlestick
    confirmation" bullet the old code emitted here was dead post-migration
    and its wording read as a trading signal. Patterns are still shown as
    informational context on the Analyze Stock raw-indicators panel via
    disclosures.evidence_gated_pattern_label.
    """
    t = pick.get("technical", 0); m = pick.get("momentum", 0)
    v = pick.get("volume", 0)
    pts: list[tuple[str, str]] = []

    if t >= 30:
        pts.append(("✅", "Trend up — price above its key moving averages"))
    elif t >= 18:
        pts.append(("🟡", "Mixed trend — only partial moving-average support"))
    else:
        pts.append(("⚠️", "Weak trend — trading below its long-term average"))

    if m >= 20:
        pts.append(("✅", "Strong momentum — RSI healthy and rising"))
    elif m >= 12:
        pts.append(("🟡", "Moderate momentum"))
    else:
        pts.append(("⚠️", "Weak momentum — limited buying thrust"))

    if v >= 10:
        pts.append(("✅", "Above-average volume — real buyer participation"))
    elif v < 6:
        pts.append(("⚠️", "Below-average volume — move needs confirmation"))

    if pick.get("entry") and hold:
        # Owner, 17 Dec 2026: buy picks follow hold-till-fade (15% stop, no target / R:R)
        from trading import watchlist_at_open as _w
        if not hasattr(_w, "hold_stop"):   # Cloud's in-place redeploy can keep the old module
            import importlib
            _w = importlib.reload(_w)
        pts.append(("🎯", f"Plan: entry ₹{pick['entry']:,.0f}, stop ₹{_w.hold_stop(pick['entry']):,.0f} "
                          f"(15% below); {_w.HOLD_SHORT.lower()}"))
    elif pick.get("entry"):
        pts.append(("🎯", f"Risk:Reward {pick.get('rr', 0):.1f}:1 — entry ₹{pick['entry']:,.0f}, "
                          f"stop ₹{pick['sl']:,.0f}, target ₹{pick['tp']:,.0f}"))
    return pts


def render_pick_analysis(pick: dict, key_prefix: str, hold: bool = False, compact: list | None = None):
    """Render reason pointers (always visible) + an always-visible "Open full
    analysis" button + a collapsed Deep Dive expander (narrative + score
    bars) for one pick.

    FIX PICKS-VIS1: the full-analysis button (the only way to reach live
    price/chart/qty for a pick) used to live INSIDE the collapsed "why did
    this score X" expander — easy to miss entirely if you never thought to
    expand a section framed as an explanation, not as "see live price here".
    Now rendered directly, unconditionally, right under the reason pointers.
    """
    tkr = pick["ticker"].replace(".NS", "")

    if compact is not None:
        with st.expander(f"Why {tkr}?", expanded=False):
            for line in compact:
                st.markdown(f'<div style="font-size:12px;margin:2px 0">{line}</div>', unsafe_allow_html=True)
            _render_pick_detail(pick, key_prefix, hold, tkr, nested=True)
        return
    _render_pick_detail(pick, key_prefix, hold, tkr)


def _render_pick_detail(pick: dict, key_prefix: str, hold: bool, tkr: str, nested: bool = False):
    pts_html = "".join(
        f'<div style="font-size:12px;color:#cfd6e6;margin:1px 0">{e}&nbsp;{txt}</div>'
        for e, txt in pick_pointers(pick, hold))
    st.markdown(f'<div style="margin:-2px 0 4px 2px">{pts_html}</div>', unsafe_allow_html=True)

    # DT1 + DT2 · source + freshness attribution on each pick. The scan
    # runs from data/fetcher.py's tiered pipeline; the shared helper
    # renders "Data as of ... via <src>" so users can see where the
    # underlying prices came from and how stale they can be.
    try:
        from dashboard.shared.ui_components import data_as_of as _pk_asof
        _ts  = str(pick.get("timestamp") or "").strip()
        _src = str(pick.get("source") or "").strip() or "yfinance"
        if not _ts:
            # No per-pick timestamp: fall back to the scan time; if that is
            # missing too, omit the stamp rather than print "as of unknown".
            _ts = str(pick.get("scan_time") or pick.get("scanned_at") or "").strip()
        _when = (_ts[11:16] + " IST") if len(_ts) >= 16 else _ts
        if _when:
            st.markdown(
                _pk_asof(_when, source=_src, ttl_hint="cache 15 min"),
                unsafe_allow_html=True,
            )
    except Exception:
        pass

    # Slice 2 (docs/UI_UX_DESIGN_2026-09.md): the "Deep Dive Analysis" page
    # is folded into Analyze Stock as a tab. Analyze Stock renders live
    # price, chart, re-anchored entry/SL/TP + suggested qty, plus the
    # full thesis / fundamentals / valuation tabs -- everything Command
    # Centre no longer computes per-card. Route straight there; the Deep
    # Dive tab is one click away for anyone who wants the LLM-prompt flow.
    if st.button(f"📊 Open full analysis for {tkr} (live price + qty)",
                 key=f"{key_prefix}_full", width="stretch"):
        st.session_state["analyze_ticker"] = pick["ticker"]
        st.session_state["_goto_page"] = "🔍 Analyze Stock"
        st.rerun()

    # an expander can't sit inside another one, so the compact card uses a plain block
    with (st.container() if nested else st.expander(f"🔍 Deep Dive — why {tkr}?", expanded=False)):
        narr = pick.get("narrative") or "No detailed narrative available for this pick."
        st.markdown(
            f'<div style="display:flex;gap:8px;background:#0c1830;border:1px solid #1d2c48;'
            f'border-radius:10px;padding:10px 12px;margin-bottom:8px">'
            f'<span style="font-size:18px">🧭</span>'
            f'<div style="font-size:13px;color:#dce6ff;line-height:1.5">'
            f'<b>Why {tkr} scored {pick.get("score", 0):.0f}/90:</b><br>{html.escape(narr)}</div></div>',
            unsafe_allow_html=True)

        st.caption("How the score was built")
        for label, cap in SCORE_BARS:
            val = float(pick.get(label.lower(), 0) or 0)
            st.markdown(f'<span style="font-size:11px;color:#8899bb">{label} '
                        f'<b style="color:#e0e0e0">{val:.0f}/{cap}</b></span>',
                        unsafe_allow_html=True)
            st.progress(min(1.0, val / cap if cap else 0.0))
