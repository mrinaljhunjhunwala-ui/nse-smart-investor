"""lab_app/ui.py — display helpers shared by the lab pages.

Built on the main app's design kit (dashboard/shared/design.py tokens + ui_components builders) so the
Lab reads like the main app: serif page titles, five-cell summary strips, kit section headers and cards.
Every colour is a design token (var(--bull) ...), never raw hex.
"""
from __future__ import annotations

import html

import pandas as pd
import streamlit as st

from dashboard.shared.ui_components import chip_pill, empty_state, gate_strip, section_header  # noqa: F401

DISCLAIMER = "Every call is model output, not a guarantee. Not SEBI-registered advice."
AUTO_NOTE = "The lab is fully automatic: it picks stocks and places its own paper trades every day. Nothing to click."
PARTS = [("trend_stage", "Trend"), ("rel_strength", "Strength"), ("high_tight", "Near high"),
         ("volume", "Volume"), ("momentum", "Momentum")]
LEGEND = ("**The 5 parts (each out of 20):** Trend = is the stock in a healthy uptrend · "
          "Strength = is it beating most other stocks · Near high = is it close to its 52-week high · "
          "Volume = are more people trading it than usual · Momentum = is the move still gaining speed.")
# action -> (token, chip tone, badge emoji)
_ACT = {"STRONG BUY": ("var(--bull)", "good", "🟢"), "BUY": ("var(--bull)", "good", "🟢"),
        "WATCH": ("var(--amber)", "warn", "🟡"), "AVOID": ("var(--bear)", "bad", "🔴"),
        "SELL": ("var(--bear)", "bad", "🔴")}
_HORIZONS = (1, 5, 20)
# Lab-only additions on top of the main theme: the pick card and its five part bars.
CSS = """<style>
.lab-card { background: var(--card-lift); border: 1px solid var(--hairline); border-radius: var(--r-base, 10px);
            padding: 14px 16px 12px; margin: 10px 0 6px 0; }
.lab-card-hd { display: flex; flex-wrap: wrap; align-items: baseline; gap: 6px 10px; }
.lab-card-sym { font-family: var(--font-serif); font-size: 24px; line-height: 1; color: var(--ink); }
.lab-card-px { font-family: var(--font-mono); font-size: 13px; color: var(--ink-mid);
               font-variant-numeric: tabular-nums; }
.lab-card-score { margin-left: auto; font-family: var(--font-mono); font-size: 20px; font-weight: 700;
                  color: var(--ink); font-variant-numeric: tabular-nums; }
.lab-card-score small { font-size: 11px; color: var(--dim); font-weight: 500; }
.lab-parts { display: grid; grid-template-columns: repeat(5, minmax(0, 1fr)); gap: 10px; margin: 12px 0 8px; }
.lab-part-k { font-size: 10px; font-weight: 600; letter-spacing: .08em; text-transform: uppercase;
              color: var(--dim); display: flex; justify-content: space-between; }
.lab-part-k b { font-family: var(--font-mono); color: var(--ink-mid); font-weight: 600; letter-spacing: 0; }
.lab-part-bar { height: 4px; background: var(--sunken); border-radius: 2px; margin-top: 4px; overflow: hidden; }
.lab-part-bar i { display: block; height: 4px; border-radius: 2px; }
.lab-card-why { font-size: 13px; line-height: 1.5; color: var(--ink-mid); max-width: 75ch; }
.lab-card-note { font-size: 12px; line-height: 1.5; color: var(--dim); margin-top: 4px; max-width: 75ch; }
.lab-pend { color: var(--faint); }
.lab-up { color: var(--bull); } .lab-dn { color: var(--bear); }
@media (max-width: 640px) { .lab-parts { grid-template-columns: repeat(3, minmax(0, 1fr)); } }
</style>"""


def name(ticker: str) -> str:
    return str(ticker).replace(".NS", "")


def esc(x) -> str:
    return html.escape(str(x))


def action_label(action) -> str:
    return f"{_ACT.get(str(action), ('', '', '⚪'))[2]} {action}"


def action_pill(action) -> str:
    return chip_pill(esc(action), _ACT.get(str(action), ("", "neutral", ""))[1])


def head(title: str, em: str = "", sub: str = "") -> None:
    """Serif page title (the main app's .page-title-serif, accent italic on `em`) + one subtitle line."""
    t = esc(title) + (f" <em>{esc(em)}</em>" if em else "")
    st.markdown(f'<h1 class="page-title-serif">{t}</h1>', unsafe_allow_html=True)
    if sub:
        st.markdown(f'<p class="page-subtitle">{sub}</p>', unsafe_allow_html=True)


def section(title: str, aside: str = "") -> None:
    st.markdown(section_header(esc(title), esc(aside)), unsafe_allow_html=True)


def strip(cells: list) -> None:
    """Summary ribbon of (label, value_html, sub) cells, one column each (at most five)."""
    cells = list(cells)[:5]
    body = gate_strip(cells).replace(
        'class="gate-strip"', f'class="gate-strip" style="grid-template-columns:repeat({len(cells)},minmax(0,1fr))"', 1)
    st.markdown(body, unsafe_allow_html=True)


def signed(x, fmt: str = "{:+.1f}%", none: str = "—") -> str:
    """A number coloured by sign (bull / bear tokens); `none` when missing."""
    if x is None or pd.isna(x):
        return f'<span class="lab-pend">{none}</span>'
    return f'<span class="{"lab-up" if x >= 0 else "lab-dn"}">{fmt.format(x)}</span>'


def how_it_works(md: str, label: str = "ⓘ How this works") -> None:
    with st.expander(label):
        st.markdown(md)


def chips(items: list) -> None:
    """items: [(label, value)] shown as compact neutral pills in one row."""
    st.markdown("".join(chip_pill(f"{esc(lab)} <b>{esc(val)}</b>") for lab, val in items),
                unsafe_allow_html=True)


def _parts_html(parts: dict, col: str) -> str:
    cells = []
    for k, lab in PARTS:
        v = parts.get(k)
        try:
            w = max(0.0, min(100.0, float(v) * 5))
            shown = f"{float(v):.0f}"
        except (TypeError, ValueError):
            w, shown = 0.0, "—"
        cells.append(f'<div><div class="lab-part-k">{lab}<b>{shown}</b></div>'
                     f'<div class="lab-part-bar"><i style="width:{w:.0f}%;background:{col}"></i></div></div>')
    return f'<div class="lab-parts">{"".join(cells)}</div>'


def card(title: str, score, reason: str, action=None, price=None, parts: dict | None = None,
         note: str = "") -> None:
    """One stock card: serif symbol, action pill, score, the five part bars, one-line reason."""
    try:
        sc = f"{float(score):.0f}"
    except (TypeError, ValueError):
        sc = "—"
    col = _ACT.get(str(action), ("var(--accent)",))[0]
    px = f'<span class="lab-card-px">₹{float(price):,.2f}</span>' if price else ""
    note_html = f'<div class="lab-card-note">{note}</div>' if note else ""
    st.markdown(
        f'<div class="lab-card"><div class="lab-card-hd"><span class="lab-card-sym">{esc(title)}</span>'
        f'{action_pill(action) if action else ""}{px}'
        f'<span class="lab-card-score">{sc}<small> /100</small></span></div>'
        f'{_parts_html(parts, col) if parts else ""}'
        f'<div class="lab-card-why">{esc(reason or "No reason recorded.")}</div>{note_html}</div>',
        unsafe_allow_html=True)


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
