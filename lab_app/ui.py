"""lab_app/ui.py — display helpers shared by the lab pages.

Built on the main app's design kit (dashboard/shared/design.py tokens + ui_components builders) so the
Lab reads like the main app: serif page titles, five-cell summary strips, kit section headers and cards.
Every colour is a design token (var(--bull) ...), never raw hex.
"""
from __future__ import annotations

import datetime as _dt
import html
import re

import pandas as pd
import streamlit as st

from dashboard.shared.ui_components import (  # noqa: F401
    chip_pill, empty_state, gate_strip, section_header, signal_table,
)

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


STAGE_WORDS = {"1": "Flat, no clear trend", "2": "In an uptrend", "3": "Topping out", "4": "In a downtrend"}


def plain_stage(text) -> str:
    """'Stage 2: price above...' -> 'In an uptrend (stage 2): price above...' (display only)."""
    return re.sub(r"^Stage ([1-4]):", lambda m: f"{STAGE_WORDS[m[1]]} (stage {m[1]}):", str(text))


def one_reason(score: dict) -> str:
    rs = score.get("reasons") or []
    return plain_stage(rs[0]) if rs else ""


# ── trade lists (Paper Trades and Experiments) ────────────────────────────────

def sell_rule(book) -> str:
    """What sells an open trade besides its stop, in plain words, from the book's own settings."""
    if book is None:
        return "Sells at the stop or target you typed, checked every evening. Otherwise you close it."
    if book.at_close:
        return "No fixed target: sells at the next morning's opening price."
    when = []
    if book.trail_pct:
        armed = f" (once it has been {book.trail_after_pct:.0%} up)" if book.trail_after_pct else ""
        when.append(f"it falls {book.trail_pct:.0%} from its best close{armed}")
    if book.fade_below is not None:
        word = {"total": "score", "score3": "steady-rise score", "climb": "long-climb score"}.get(
            book.score_key, "combined score")
        when.append(f"the {word} falls below {book.fade_below:.0f}")
    if book.exit_stage4:
        when.append("the trend turns down")
    if book.repick:
        when.append(f"it drops out of the monthly top {book.max_open}"
                    + (" or the whole market turns down" if book.rising_only else ""))
    if book.exit_actions:
        when.append("the lab rates it Avoid or Sell")
    parts = []
    if when:
        parts.append("when " + (", ".join(when)))
    if book.max_sessions:
        parts.append(f"after {book.max_sessions} trading days")
    rest = ", or ".join(parts)
    target = book.target_pct or book.target_atr
    if not rest:
        return "Sells at its target price." if target else "No fixed target."
    line = f"Sells at its target price, or {rest}" if target else f"No fixed target: sells {rest}"
    weekly = book.pit and (book.fade_below is not None or book.exit_stage4)
    return line + (" (score and trend are checked once a week)." if weekly else ".")


def _books() -> dict:
    """strategy -> book; {} when the lab engine is missing."""
    try:
        from analysis.lab.books import BOOKS
    except Exception:
        return {}
    return {b.strategy: b for b in BOOKS}


def _num(v):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return None if v != v else v


def _rupees(v) -> str:
    v = _num(v)
    return f"₹{v:,.2f}" if v else "—"


def net_result(entry, exit_, qty):
    """(₹, %) after charges, before tax; (None, None) when a price is missing."""
    entry, exit_ = _num(entry), _num(exit_)
    if not entry or not exit_:
        return None, None
    try:
        from analysis.lab.costs import trade_result
    except Exception:
        return None, None
    r = trade_result(entry, exit_, int(qty))
    return r["net"], r["net_pct"]


def price_now(trade: dict, prices: dict, as_of: str | None):
    """Last close for an open trade; None if there is none, or the trade is newer than that close."""
    if not as_of or str(trade.get("timestamp"))[:10] > as_of:
        return None
    return prices.get(trade.get("ticker"))


def _day(iso) -> str:
    try:
        return _dt.date.fromisoformat(str(iso)[:10]).strftime("%d %b")
    except ValueError:
        return "—"


def held_for(bought, until) -> str:
    try:
        n = (_dt.date.fromisoformat(str(until)[:10]) - _dt.date.fromisoformat(str(bought)[:10])).days
    except ValueError:
        return "—"
    return f"Held for {n} day{'' if n == 1 else 's'}"


def open_trades(df: pd.DataFrame, prices: dict, as_of: str | None, today: _dt.date) -> None:
    """Open trades, one table per selling rule, with that rule written above it."""
    books = _books()
    for strategy, group in df.groupby(df["strategy"].fillna(""), sort=False):
        book = books.get(strategy)
        trades = group.sort_values("timestamp", ascending=False).to_dict("records")
        has_tp = any(_num(t.get("tp")) for t in trades)
        head = [("Stock", "l"), ("Shares", "r"), ("Bought", "l"), ("Entry", "r"), ("Price now", "r"),
                ("P&L %", "r"), ("P&L ₹", "r"), ("Stop", "r")] + ([("Target", "r")] if has_tp else [])
        rows = []
        for t in trades:
            now = price_now(t, prices, as_of)
            net, net_pct = net_result(t["price"], now, t["quantity"])
            row = [f"<b>{esc(name(t['ticker']))}</b>", f"{int(t['quantity'])}",
                   f"{_day(t['timestamp'])}<br><small>{held_for(t['timestamp'], today)}</small>",
                   _rupees(t["price"]), _rupees(now), signed(net_pct), signed(net, "₹{:+,.0f}"), _rupees(t.get("sl"))]
            rows.append(row + ([_rupees(t.get("tp"))] if has_tp else []))
        st.markdown(f"**{book.name if book else 'Added by hand'}**  \n{sell_rule(book)}")
        st.markdown(signal_table(head, rows), unsafe_allow_html=True)
    note = (f"Price now = the close on {_day(as_of)} (— = no price yet, for example bought after that close)."
            if as_of else "No recent prices, so profit and loss cannot be shown right now.")
    st.caption(note + " P&L = what you would keep if sold at that price: after charges, before tax. "
                      "Stop = the lab sells if the price falls to this.")


def closed_trades(df: pd.DataFrame, reviews: dict | None = None) -> None:
    """Finished trades, newest sale first, with the reason sold in words."""
    books = _books()
    trades = df.assign(_sold=df["exit_time"].fillna("").astype(str)).sort_values("_sold", ascending=False)
    head = [("Stock", "l"), ("Bought", "l"), ("Sold", "l"), ("Entry", "r"), ("Exit", "r"), ("Result %", "r"),
            ("Result ₹", "r"), ("Why sold", "l")] + ([("Review", "l")] if reviews else [])
    rows = []
    for t in trades.to_dict("records"):
        net, net_pct = net_result(t["price"], t["exit_price"], t["quantity"])
        book = books.get(t.get("strategy"))
        label = esc(book.name.split(":")[0]) if book else "Added by hand"
        why = t.get("exit_reason")
        row = [f"<b>{esc(name(t['ticker']))}</b><br><small>{label}</small>",
               f"{_day(t['timestamp'])}<br><small>{held_for(t['timestamp'], t.get('exit_time'))}</small>",
               _day(t.get("exit_time")), _rupees(t["price"]), _rupees(t["exit_price"]), signed(net_pct),
               signed(net, "₹{:+,.0f}"), esc(why if isinstance(why, str) and why else "No reason recorded")]
        if reviews:
            row.append(esc((reviews.get(str(t.get("id"))) or {}).get("label") or "—"))
        rows.append(row)
    st.markdown(signal_table(head, rows), unsafe_allow_html=True)


def per_stock(df: pd.DataFrame) -> pd.DataFrame:
    """One row per stock the lab said BUY / STRONG BUY, best result first.

    ret_1d / ret_5d are from the first day it was picked; best is the highest of the 1, 5 and 20-day
    checks over every day it was picked."""
    from analysis.verdict_ledger import dedupe_picks
    cols = ["ticker", "times", "first", "ret_1d", "ret_5d", "best"]
    d = df[df["verdict"].isin(("BUY", "STRONG BUY"))] if "verdict" in df else df.iloc[0:0]
    if d.empty:
        return pd.DataFrame(columns=cols)
    out = []
    for ticker, g in dedupe_picks(d).groupby("ticker"):
        g = g.sort_values("logged_date", kind="stable")
        checks = g.reindex(columns=["ret_1d", "ret_5d", "ret_20d"]).apply(pd.to_numeric, errors="coerce")
        out.append([ticker, len(g), str(g["logged_date"].iloc[0]), checks["ret_1d"].iloc[0],
                    checks["ret_5d"].iloc[0], checks.max().max()])
    return pd.DataFrame(out, columns=cols).sort_values(["best", "ret_5d"], ascending=False, na_position="last")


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
