"""NSE's own market-data service (MCP) as the second live-price source, after Upstox.

No key or sign-up. NSE says it runs 1-3 minutes behind and is "for information and learning",
not for real-time trading or commercial products (https://www.nseindia.com/nse-mcp): fine for
this private paper-trading app, revisit if the app is ever offered to anyone else.
NSE_MCP_DISABLED=1 turns it off. Never raises.
"""
from __future__ import annotations

import datetime as _dt
import json
import logging
import math
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from typing import Dict, List, Optional

import requests

_log = logging.getLogger("data.nse_mcp")

URL = "https://mcp.nseindia.in/cmmkt/mcp"
SOURCE = "nse"
_IST = _dt.timezone(_dt.timedelta(hours=5, minutes=30))
_TIMEOUT = 8
_WORKERS = 8
_FAIL_THRESHOLD = 3
_COOLDOWN_S = 300.0

_lock = threading.Lock()
_state = {"session": None, "fails": 0, "open_until": 0.0}


def enabled() -> bool:
    return os.environ.get("NSE_MCP_DISABLED", "").strip() not in ("1", "true", "yes")


def reset() -> None:
    with _lock:
        _state.update(session=None, fails=0, open_until=0.0)


def _down() -> bool:
    return time.monotonic() < _state["open_until"]


def _record(ok: bool) -> None:
    with _lock:
        if ok:
            _state["fails"] = 0
            return
        _state["session"] = None          # an expired session is rebuilt on the next call
        _state["fails"] += 1
        if _state["fails"] >= _FAIL_THRESHOLD:
            _state.update(fails=0, open_until=time.monotonic() + _COOLDOWN_S)
            _log.warning("nse_mcp: not answering, skipped for %ds", int(_COOLDOWN_S))


def _post(body: dict, session: Optional[str]):
    headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
    if session:
        headers["mcp-session-id"] = session
    r = requests.post(URL, json=body, headers=headers, timeout=_TIMEOUT)
    r.raise_for_status()
    return r


def _payload(text: str) -> dict:
    """The JSON-RPC reply, whether sent plain or as a server-sent event."""
    lines = [ln[5:] for ln in text.splitlines() if ln.startswith("data:")]
    return json.loads(lines[-1] if lines else text)


def _session() -> str:
    with _lock:
        if _state["session"]:
            return _state["session"]
    r = _post({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-06-18", "capabilities": {},
        "clientInfo": {"name": "price-reader", "version": "1"}}}, None)
    sid = r.headers.get("mcp-session-id") or ""
    _post({"jsonrpc": "2.0", "method": "notifications/initialized"}, sid)
    with _lock:
        _state["session"] = sid
    return sid


def parse_quote(data: dict, now: Optional[_dt.datetime] = None) -> Optional[dict]:
    """cm_get_stock_quote's answer -> the app's quote dict, or None."""
    stock = (data or {}).get("stock") or {}
    try:
        price = float(stock["lastTradedPrice"])
        seen = _dt.datetime.fromisoformat(str(stock["latestTimestamp"])).replace(tzinfo=_IST)
    except (KeyError, TypeError, ValueError):
        return None                       # no price, or no time: its age is unknown
    if not (math.isfinite(price) and price > 0):
        return None

    def num(key):
        try:
            v = float(stock.get(key) or 0)
        except (TypeError, ValueError):
            return 0.0
        return v if math.isfinite(v) and v > 0 else 0.0

    prev = num("preClosePrice")
    out = {"price": price, "prev_close": prev or price,
           "chg_pct": (price / prev - 1) * 100 if prev else None,
           "source": SOURCE, "as_of": seen.isoformat(timespec="seconds")}
    for ours, theirs in (("high", "highPrice"), ("low", "lowPrice"), ("volume", "volume")):
        if num(theirs):
            out[ours] = int(num(theirs)) if ours == "volume" else num(theirs)
    try:
        from data.price_store import last_completed_session
        if seen.date() < last_completed_session(now):
            out["eod"] = True
    except Exception as e:                                      # noqa: BLE001
        _log.debug("nse_mcp: age check skipped: %s", e)
    return out


def get_quote(symbol: str) -> Optional[dict]:
    """One NSE quote, or None (BSE-only and index tickers are not asked)."""
    sym = str(symbol).strip().upper()
    if not enabled() or _down() or sym.startswith("^") or sym.endswith(".BO"):
        return None
    try:
        r = _post({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
            "name": "cm_get_stock_quote", "arguments": {"symbol": sym.removesuffix(".NS")}}}, _session())
        text = _payload(r.text)["result"]["content"][0]["text"]
    except Exception as e:                                      # noqa: BLE001
        _log.debug("nse_mcp: %s failed: %s", sym, e)
        _record(False)
        return None
    _record(True)
    try:
        return parse_quote(json.loads(text))
    except ValueError:                    # plain words, e.g. unknown symbol
        return None


def get_batch_quotes(symbols: List[str], max_wait_s: float = 60.0) -> Dict[str, dict]:
    """{symbol: quote} for those NSE answered within max_wait_s."""
    if not symbols or not enabled() or _down():
        return {}
    pool = ThreadPoolExecutor(max_workers=_WORKERS)
    try:
        futs = {pool.submit(get_quote, s): s for s in symbols}
        done, _ = wait(list(futs), timeout=max_wait_s)
        return {futs[f]: f.result() for f in done if f.result()}
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
