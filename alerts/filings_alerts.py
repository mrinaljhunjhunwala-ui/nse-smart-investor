"""alerts/filings_alerts.py — every new NSE filing for the owner's holdings and watchlist (Telegram).

check_filings(state, today, now=None)
    Hourly in market hours (VM job `filings`). Unlike the catalyst alerts there is no price check, no
    classifier gate and no daily cap: a filing for a stock the owner holds or watches is always sent,
    once. Results, dividends and "Outcome of Board Meeting" notes never reached the owner before,
    because the catalyst engine only reports filings whose own text names a result or action.
    Window = since the previous session close (the first run of a day picks up overnight filings);
    a filing is sent once per day via its state key (shortcut: a filing from the last minutes before
    the close can repeat the next morning, accepted).
"""
from __future__ import annotations

import datetime as _dt
from typing import Any, List, Optional

IST = _dt.timezone(_dt.timedelta(hours=5, minutes=30))
KEY_PREFIX = "filing_"
MAX_LINES = 25
# Category -> plain-words hint, for filings whose NSE text never says what was decided.
_HINTS = {
    "outcome of board meeting": "results, dividend or other decisions are inside the PDF",
    "financial results": "results filed",
}


def _symbols_in(obj: Any, depth: int = 3) -> List[str]:
    """Every symbol in a holdings / watchlist value (list of str or of {"ticker"|"symbol": ..})."""
    if depth < 0 or obj is None:
        return []
    if isinstance(obj, str):
        return [obj]
    if isinstance(obj, dict):
        return [v for k in ("ticker", "symbol") if isinstance((v := obj.get(k)), str)]
    if isinstance(obj, list):
        return [s for x in obj for s in _symbols_in(x, depth - 1)]
    return []


def my_symbols() -> set:
    """Holdings + the owner's watchlist (both stored lists), as bare NSE symbols."""
    import trade_store as store
    out = set()
    for key in ("manual_portfolio_holdings", "watchlist", "my_watchlist_rows"):
        try:
            syms = _symbols_in(store.kv_get(key, None))
            out |= {s.upper().replace(".NS", "").replace(".BO", "").strip() for s in syms}
        except Exception as e:                              # noqa: BLE001
            print(f"[filings] could not read {key}: {type(e).__name__}: {e}")
    try:
        from utils.portfolios import where_held
        out |= set(where_held())                    # every portfolio (Angel One, Papa)
    except Exception as e:                              # noqa: BLE001
        print(f"[filings] could not read portfolios: {type(e).__name__}: {e}")
    out.discard("")
    return out


def line_for(f: dict, h) -> str:
    cat = str(f.get("category") or f.get("headline") or "Filing").strip()
    hint = _HINTS.get(cat.lower())
    detail = " ".join(str(f.get("detail") or "").split())
    if hint or not detail or detail.lower().startswith(cat.lower()):
        detail = ""
    note = f" — {hint}" if hint else (f": {detail[:110]}" if detail else "")
    url = str(f.get("url") or "")
    link = f' <a href="{h(url)}">PDF</a>' if url.startswith("http") else ""
    return f"<b>{h(f['symbol'])}</b> {f['when']:%d %b %H:%M} · {h(cat)}{h(note)}{link}"


def _key(f: dict) -> str:
    return f"{KEY_PREFIX}{str(f['symbol']).upper()}_{f['when']:%Y%m%d%H%M%S}_{(f.get('category') or '')[:12]}"


def select_new(filings: List[dict], mine: set, state: dict, today: str) -> List[dict]:
    """Filings of my stocks not yet sent today, oldest first."""
    out = []
    for f in sorted(filings, key=lambda r: r["when"]):
        sym = str(f.get("symbol") or "").upper()
        if sym in mine and state.get(_key(f)) != today:
            out.append(f)
    return out


def check_filings(state: dict, today: str, now: Optional[_dt.datetime] = None) -> int:
    """Send new filings for holdings/watchlist. Returns 1 if a message went out. Never raises."""
    try:
        from alerts.catalyst_alerts import _holidays, _now, previous_session_close
        from alerts.check_alerts import _h, _mark_fired, dispatch
        from data.nse_announcements import announcements_failed, fetch_announcements
        n = _now(now)
        mine = my_symbols()
        if not mine:
            print("[filings] no holdings or watchlist found — nothing to check")
            return 0
        since = previous_session_close(n - _dt.timedelta(minutes=1), _holidays())
        found = fetch_announcements(since, n)
        if not found and announcements_failed():
            print("[filings] no source answered: filings not checked")
            if state.get("filings_unchecked") == today:
                return 0
            if dispatch("📄 <b>Couldn't check filings</b>\nNone of NSE or BSE answered at "
                        f"{n:%H:%M} IST. This is not the same as no new filings.",
                        subject="Filings not checked — NSE Smart Investor"):
                _mark_fired(state, "filings_unchecked", today)
                return 1
            return 0
        new = select_new(found, mine, state, today)
        if not new:
            print(f"[filings] no new filings for {len(mine)} stocks since {since:%d %b %H:%M}")
            return 0
        try:
            from data.filings_log import add
            add([(_key(f), f) for f in new])              # saved for the Filings tab, whether or not Telegram works
        except Exception as e:                              # noqa: BLE001
            print(f"[filings] could not save the filings list: {type(e).__name__}: {e}")
        shown = new[:MAX_LINES]
        more = f"\n…and {len(new) - len(shown)} more on NSE." if len(new) > len(shown) else ""
        msg = (f"📄 <b>New filings on your stocks</b> ({n:%H:%M} IST)\n"
               + "\n".join(line_for(f, _h) for f in shown) + more
               + "\n<i>Filings are shown as filed; open the PDF for the decision.</i>")
        if dispatch(msg, subject="New filings — NSE Smart Investor"):
            for f in shown:
                _mark_fired(state, _key(f), today)
            return 1
        return 0
    except Exception as e:                                  # noqa: BLE001
        print(f"[filings] failed: {type(e).__name__}: {e}")
        return 0
