"""lab_app/ui.py — small display helpers shared by the lab pages (dark palette, plain words)."""
from __future__ import annotations

import html

import pandas as pd
import streamlit as st

DISCLAIMER = "Every call is model output, not a guarantee. Not SEBI-registered advice."
AUTO_NOTE = "The lab is fully automatic: it picks stocks and places its own paper trades every day. Nothing to click."
PARTS = [("trend_stage", "Trend"), ("rel_strength", "Strength"), ("high_tight", "Near high"),
         ("volume", "Volume"), ("momentum", "Momentum")]
LEGEND = ("**The 5 parts (each out of 20):** Trend = is the stock in a healthy uptrend · "
          "Strength = is it beating most other stocks · Near high = is it close to its 52-week high · "
          "Volume = are more people trading it than usual · Momentum = is the move still gaining speed.")
# action -> (text colour, badge emoji)
_ACT = {"STRONG BUY": ("#6faa84", "🟢"), "BUY": ("#6faa84", "🟢"), "WATCH": ("#d6a64c", "🟡"),
        "AVOID": ("#c77070", "🔴"), "SELL": ("#c77070", "🔴")}
_HORIZONS = (1, 5, 20)


def name(ticker: str) -> str:
    return str(ticker).replace(".NS", "")


def action_label(action) -> str:
    return f"{_ACT.get(str(action), ('', '⚪'))[1]} {action}"


def badge(action) -> str:
    col = _ACT.get(str(action), ("#8a8d95", ""))[0]
    return (f'<span style="color:{col};border:1px solid {col};border-radius:6px;padding:2px 8px;'
            f'font-size:12px;font-weight:700;letter-spacing:.5px">{html.escape(str(action))}</span>')


def chips(items: list) -> None:
    """items: [(label, value)] shown as compact pills in one row."""
    body = "".join(
        f'<span style="display:inline-block;background:rgba(255,255,255,.05);border:1px solid #2a2d33;'
        f'border-radius:999px;padding:4px 12px;margin:0 8px 8px 0;font-size:13px;color:#c3c1ba">'
        f'{html.escape(str(lab))} <b style="color:#e8e6e0">{html.escape(str(val))}</b></span>'
        for lab, val in items)
    st.markdown(body, unsafe_allow_html=True)


def card(title: str, score, reason: str, action=None) -> None:
    """One stock card: name, optional action badge, score bar, one-line reason."""
    try:
        pct_w = max(0, min(100, float(score)))
    except (TypeError, ValueError):
        pct_w = 0
    col = _ACT.get(str(action), ("#d6a64c", ""))[0]
    st.markdown(
        f'<div style="background:rgba(255,255,255,.03);border:1px solid #2a2d33;border-left:3px solid {col};'
        f'border-radius:10px;padding:12px 16px;margin:8px 0">'
        f'<div style="display:flex;justify-content:space-between;align-items:center">'
        f'<span style="font-size:17px;font-weight:700;color:#e8e6e0">{html.escape(title)}</span>'
        f'<span>{badge(action) if action else ""} <b style="font-family:monospace;color:#e8e6e0;'
        f'margin-left:8px">{html.escape(str(score))}/100</b></span></div>'
        f'<div style="background:#1b1d22;border-radius:4px;height:6px;margin:8px 0"><div style="width:{pct_w}%;'
        f'background:{col};height:6px;border-radius:4px"></div></div>'
        f'<div style="font-size:13px;color:#9a9ca3">{html.escape(reason or "No reason recorded.")}'
        f'</div></div>', unsafe_allow_html=True)


def one_reason(score: dict) -> str:
    rs = score.get("reasons") or []
    return str(rs[0]) if rs else ""


def pct(x) -> str:
    return "pending" if x is None or pd.isna(x) else f"{x:+.2f}%"


def calls_summary(df: pd.DataFrame) -> dict:
    """Per horizon: how many calls are graded, avg return, avg Nifty, avg gap, hit rate."""
    out = {}
    for h in _HORIZONS:
        r, n = f"ret_{h}d", f"nifty_ret_{h}d"
        if df is None or df.empty or r not in df:
            out[h] = {"n": 0}
            continue
        d = df[df[r].notna()]
        nifty = d[n] if n in d else pd.Series(dtype=float)
        out[h] = {"n": len(d),
                  "ret": float(d[r].mean()) if len(d) else None,
                  "nifty": float(nifty.mean()) if nifty.notna().any() else None,
                  "hit": float((d[r] > 0).mean() * 100) if len(d) else None}
        if out[h].get("ret") is not None and out[h]["nifty"] is not None:
            out[h]["gap"] = out[h]["ret"] - out[h]["nifty"]
    return out
