"""data/filings_log.py — the app's saved list of filings on the owner's stocks (newest first).

Written by the VM job (alerts/filings_alerts.py, alerts/filings_enrich.py), read by the Filings tab on
Watchlist & Notes. One JSON list under a system key in trade_store; capped so it never grows forever.
Each row: key, symbol, when (ISO, IST), category, detail, url, facts (list of short strings),
summary (plain-words meaning, may be empty), enriched (True once the PDF was read or given up on).
"""
from __future__ import annotations

from typing import Any, Dict, List

KV_KEY = "filings_log"
KV_USER = "_system"
MAX_ROWS = 500


def load() -> List[Dict[str, Any]]:
    try:
        import trade_store as store
        rows = store.kv_get(KV_KEY, None, user_id=KV_USER)
        return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []
    except Exception:                                       # noqa: BLE001 — the page must still render
        return []


def save(rows: List[Dict[str, Any]]) -> bool:
    import trade_store as store
    rows = sorted(rows, key=lambda r: r.get("when", ""), reverse=True)[:MAX_ROWS]
    return bool(store.kv_set(KV_KEY, rows, user_id=KV_USER))


def row_from_filing(f: dict, key: str) -> Dict[str, Any]:
    return {"key": key, "symbol": str(f["symbol"]).upper(), "when": f["when"].isoformat(timespec="seconds"),
            "category": str(f.get("category") or f.get("headline") or ""),
            "detail": " ".join(str(f.get("detail") or "").split())[:300],
            "url": str(f.get("url") or ""), "facts": [], "summary": "", "enriched": False}


def add(filings: List[tuple]) -> int:
    """filings: [(key, filing dict)]. Adds the ones not saved yet; returns how many were new."""
    rows = load()
    have = {r.get("key") for r in rows}
    new = [row_from_filing(f, k) for k, f in filings if k not in have]
    if new:
        save(rows + new)
    return len(new)
