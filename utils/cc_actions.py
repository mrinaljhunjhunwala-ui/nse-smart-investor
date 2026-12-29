"""utils/cc_actions.py — the "what needs you" lists at the top of Command Centre (no Streamlit).

It only reads what the app already decided (today's picks, the saved stop on each practice trade, the
score-below-40 sell rule); it scores nothing and picks nothing.
"""
from __future__ import annotations

import datetime as _dt

SELL_SCORE = 40          # the hold rule: sell when the score falls below this
NEAR_PCT = 3.0           # "close to its sell price"


def _sym(t) -> str:
    return str(t or "").upper().replace(".NS", "")


def _num(v) -> float:
    try:
        f = float(v)
        return f if f == f else 0.0
    except (TypeError, ValueError):
        return 0.0


def buys(picks: dict) -> list:
    """Today's picks that are real BUYs: [{symbol, pick}] in the scan's order."""
    return [{"symbol": _sym(b.get("ticker")), "pick": b} for b in (picks or {}).get("buys", [])
            if not b.get("not_buy_reason") and b.get("tier") != "watch" and _num(b.get("entry")) > 0]


def holdings_actions(picks: dict, open_rows: list, quotes: dict) -> tuple:
    """(sell, check) for open practice trades: [(symbol, plain-words reason)], one line per stock."""
    weak = {_sym(s.get("ticker")): _num(s.get("score")) for s in (picks or {}).get("sells", [])}
    sell, check = {}, {}
    for r in open_rows or []:
        s = _sym(r.get("ticker"))
        if not s:
            continue
        price = _num(((quotes or {}).get(f"{s}.NS") or {}).get("price"))
        stop = _num(r.get("sl"))
        short = str(r.get("side") or "").upper() == "SELL"
        if price and stop and (price >= stop if short else price <= stop):
            sell[s] = f"reached its stop of ₹{stop:,.2f} (now ₹{price:,.2f})"
        elif not short and s in weak and weak[s] < SELL_SCORE:
            sell[s] = f"score has fallen to {weak[s]:.0f}, below {SELL_SCORE}"
        elif price and stop and abs(price / stop - 1) * 100 <= NEAR_PCT:
            check[s] = f"close to its stop of ₹{stop:,.2f} (now ₹{price:,.2f})"
        elif not price and s not in sell:
            check.setdefault(s, "no live price just now")
    return list(sell.items()), [(s, why) for s, why in check.items() if s not in sell]


def _day(iso) -> str:
    try:
        d = _dt.date.fromisoformat(str(iso)[:10])
    except ValueError:
        return ""
    return f"{d.day} {d:%b}"


def main_vs_lab_html(data) -> str:
    """The small Main / Lab / average stock box. `data` is what tools/main_vs_lab.summary() returns."""
    head = ('<div style="font-size:16px;font-weight:800;color:var(--ink)">Main vs Lab, against the '
            'average stock</div>')
    small = '<div style="font-size:12px;color:var(--dim);margin-top:4px">{}</div>'
    if not data or not data.get("apps"):
        return head + small.format("The first figures appear after the server's next 7 pm report.")
    cells = ""
    for app in ("Main", "Lab"):
        a = data["apps"].get(app) or {}
        v = a.get("vs_avg")
        if v is None:
            text, color = "no settled calls yet", "dim"
        elif abs(v) < 0.005:
            text, color = "level", "dim"
        else:
            text = f"₹{abs(v):.2f} {'ahead' if v > 0 else 'behind'}"
            color = "bull" if v > 0 else "bear"
        cells += (f'<div style="min-width:170px"><div style="font-size:12px;color:var(--dim)">{app} '
                  f'({int(a.get("n") or 0)} buy calls)</div><div style="font-size:20px;font-weight:800;'
                  f'color:var(--{color})">{text}</div></div>')
    note = (f"For every ₹100 put into a BUY call and held 5 trading days, after charges, before tax "
            f"(the 7 pm Telegram note shows these calls before charges). "
            f"Same dates for both, from {_day(data.get('start')) or 'the start'}. Updated {_day(data.get('date'))}.")
    if data.get("too_early"):
        note += " Too early to name a winner."
    return head + f'<div style="display:flex;gap:24px;flex-wrap:wrap;margin-top:6px">{cells}</div>' + small.format(note)
