"""alerts/lab_watchlist.py — the Lab app's Tomorrow's Watchlist on Telegram (owner, 28 Dec 2026).

Sent once a day by scripts/lab_daily.py, right after the Lab's 16:20 scan is saved. Same groups and
order as the Lab page: dips in strong stocks (lab score 70+), then breakouts, best lab score first.
Breakdowns are warnings, so they stay in the app. Changes no score, pick or paper order. Every message
says the list is early and unproven, with its own record so far."""
from __future__ import annotations

import datetime as _dt
from typing import Optional

SENT_KEY = "lab_watchlist_sent"      # lab kv: the last day sent, so a re-run of the job stays quiet
KV_USER = "_system"
PER_GROUP = 3                        # with details; the next few are named on one line
ALSO_MAX = 5
GROUPS = (("dip", "📉 <b>Strong stocks after a short dip</b>"), ("breakout", "🚀 <b>Breakouts</b>"))


def groups(rows: list) -> dict:
    """{bucket: scan rows}, as on the Lab page (lab_app/pages/watchlist.py)."""
    from analysis.lab.watchlist_rules import DIP_MIN_SCORE

    def score(r):
        return float(r["score"].get("total") or 0)
    out = {}
    for key, _ in GROUPS:
        hit = [(r, b) for r in rows for b in r.get("buckets") or [] if b.get("bucket") == key
               and (key != "dip" or score(r) >= DIP_MIN_SCORE)]
        hit.sort(key=lambda rb: (score(rb[0]), -(rb[1].get("rsi2") or 0)), reverse=True)
        out[key] = [r for r, _b in hit]
    return out


def record_line(rec: Optional[dict]) -> str:
    """The list's own 5-day record (analysis.tw_scorecard.buy_vs_avg) in one plain sentence."""
    if not rec or not rec.get("sessions"):
        return "⚠️ Early and unproven: no results to judge it on yet."
    n, pts = rec["sessions"], round(rec["net_vs_avg"], 1) + 0.0
    how = f"{abs(pts):.1f}% {'ahead of' if pts > 0 else 'behind'}" if pts else "level with"
    return (f"⚠️ Early and unproven: {n} day{'s' if n != 1 else ''} of lists so far, {how} "
            "the average stock after a week.")


def watchlist_lines(rows: list, day: _dt.date, rec: Optional[dict] = None, falling: bool = False) -> list:
    """Message lines, or [] when neither group has a stock."""
    from alerts.check_alerts import _FOOTER, _base_symbol, _h, _pick_stop, _stock_line
    from analysis.action_labels import action_display_label
    found = groups(rows)
    if not any(found.values()):
        return []
    lines = [f"🧪 <b>LAB: Tomorrow's Watchlist</b> · {day:%a} {day.day} {day:%b}", record_line(rec)]
    if falling:
        lines.append("Market: Nifty is in a long fall, so buy smaller.")
    for key, title in GROUPS:
        items = found[key]
        if not items:
            continue
        lines.append(title)
        for r in items[:PER_GROUP]:
            word = action_display_label(str(r["score"].get("action") or "WATCH"))
            buy = word in ("BUY", "STRONG BUY")
            lines.append(_stock_line(word, _base_symbol(r["ticker"]), r.get("price"),
                                     _pick_stop({}, r.get("price")) if buy else None, hold=buy,
                                     extra=f"Lab score {float(r['score'].get('total') or 0):.0f}/100"))
        also = [_h(_base_symbol(r["ticker"])) for r in items[PER_GROUP:]]
        if also:
            more = len(also) - ALSO_MAX
            tail = f" and {more} more in the Lab app" if more > 0 else ""
            lines.append("Also: " + ", ".join(also[:ALSO_MAX]) + tail)
    lines += ["Sell if it falls 15% below your buy price, or its Lab score drops below 40.", _FOOTER]
    return lines


def _record() -> Optional[dict]:
    """The Lab list's settled 5-day results from the lab ledger; None when unreadable."""
    try:
        from analysis.tw_scorecard import buy_vs_avg
        from analysis.verdict_ledger import load_ledger, tw_buckets
        from lab_app.common import main_ew
        df = load_ledger(source="lab_tomorrow_watchlist", limit=20_000)
        if df.empty:
            return None
        df["bucket"] = df["id"].map(tw_buckets(df["id"].tolist()))
        return buy_vs_avg(df, ew=main_ew())
    except Exception as e:                                  # noqa: BLE001
        print(f"[lab-watchlist] record not read: {type(e).__name__}: {e}")
        return None


def send(rows: list, day: _dt.date, falling: bool = False) -> int:
    """1 when today's list went out. Quiet on a re-run and for any day but today (IST)."""
    import trade_store as store
    from alerts.check_alerts import _IST, dispatch
    if day != _dt.datetime.now(_IST).date() or store.kv_get(SENT_KEY, None, user_id=KV_USER) == day.isoformat():
        return 0
    lines = watchlist_lines(rows, day, _record(), falling)
    if not lines or not dispatch("\n".join(lines), subject="Lab: Tomorrow's Watchlist"):
        return 0
    store.kv_set(SENT_KEY, day.isoformat(), user_id=KV_USER)
    return 1
