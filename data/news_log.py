"""data/news_log.py — the evening news ratings (alerts/news_evening.py), newest first.

Same pattern as data/filings_log.py: one JSON list under a system key in trade_store, capped. Each row:
key, date (the session the news belongs to), when, symbol, source (results / filing / news), rating
(good / routine / bad), reason, url, is_results, results_date (the real filing date of results, else
None), and the tracking numbers filled later: base_close, gap_pct, ret_5d, ret_20d, ew_5d, ew_20d.
"""
from __future__ import annotations

import datetime as _dt
from typing import Any, Dict, List

KV_KEY = "news_ratings"
KV_USER = "_system"
MAX_ROWS = 2000
BADGE_DAYS = 4          # a "good news tonight" badge stays until the next evening run (weekends, holidays)


def load() -> List[Dict[str, Any]]:
    try:
        import trade_store as store
        rows = store.kv_get(KV_KEY, None, user_id=KV_USER)
        return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []
    except Exception:                                       # noqa: BLE001 — pages must still render
        return []


def save(rows: List[Dict[str, Any]]) -> bool:
    import trade_store as store
    rows = sorted(rows, key=lambda r: (r.get("date", ""), r.get("when", "")), reverse=True)[:MAX_ROWS]
    return bool(store.kv_set(KV_KEY, rows, user_id=KV_USER))


def good_tonight(rows: List[Dict[str, Any]] = None, today: _dt.date = None) -> Dict[str, str]:
    """{SYMBOL: reason} for the 🟢 rows of the newest rated date, if it is recent enough."""
    rows = load() if rows is None else rows
    dates = sorted({str(r.get("date", "")) for r in rows if r.get("date")})
    if not dates:
        return {}
    last = dates[-1]
    today = today or _dt.date.today()
    try:
        if (today - _dt.date.fromisoformat(last)).days > BADGE_DAYS:
            return {}
    except ValueError:
        return {}
    out: Dict[str, str] = {}
    for r in rows:
        if r.get("date") == last and r.get("rating") == "good":
            out.setdefault(str(r.get("symbol", "")).upper(), str(r.get("reason") or ""))
    return out
