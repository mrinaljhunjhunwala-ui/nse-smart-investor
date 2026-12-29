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
_ONE_BY_ONE = 25       # above this, ask by first letter instead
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


def _letter(prefix: str, now: Optional[_dt.datetime] = None) -> Dict[str, dict]:
    """{NSE symbol: quote} for every listed stock starting with prefix (one call, up to 500)."""
    if _down():
        return {}
    try:
        r = _post({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
            "name": "cm_get_equity_stocks", "arguments": {"limit": 500, "symbolFilter": prefix}}}, _session())
        stocks = json.loads(_payload(r.text)["result"]["content"][0]["text"])["stocks"]
    except Exception as e:                                      # noqa: BLE001
        _log.debug("nse_mcp: list %s failed: %s", prefix, e)
        _record(False)
        return {}
    _record(True)
    out: Dict[str, dict] = {}
    for st in stocks:
        q = parse_quote({"stock": st}, now)
        if q and (st.get("series") == "EQ" or st.get("symbol") not in out):
            out[st.get("symbol")] = q
    return out


def _by_letter(symbols: List[str], pool: ThreadPoolExecutor, deadline: float) -> Dict[str, dict]:
    """Large batches: one list call per first letter instead of one call per stock."""
    want = {s: str(s).strip().upper().removesuffix(".NS") for s in symbols}
    want = {s: n for s, n in want.items() if n and not n.startswith("^") and not n.endswith(".BO")}
    futs = [pool.submit(_letter, c) for c in sorted({n[0] for n in want.values()})]
    done, _ = wait(futs, timeout=max(0.0, deadline - time.monotonic()))
    found: Dict[str, dict] = {}
    for f in done:
        found.update(f.result())
    return {s: found[n] for s, n in want.items() if n in found}


def get_batch_quotes(symbols: List[str], max_wait_s: float = 60.0) -> Dict[str, dict]:
    """{symbol: quote} for those NSE answered within max_wait_s."""
    if not symbols or not enabled() or _down():
        return {}
    deadline = time.monotonic() + max_wait_s
    pool = ThreadPoolExecutor(max_workers=_WORKERS)
    try:
        out = _by_letter(symbols, pool, deadline) if len(symbols) > _ONE_BY_ONE else {}
        rest = [s for s in symbols if s not in out]
        if len(rest) <= _ONE_BY_ONE:      # few left (SME and other boards): ask for each
            futs = {pool.submit(get_quote, s): s for s in rest}
            done, _ = wait(list(futs), timeout=max(0.0, deadline - time.monotonic()))
            out.update({futs[f]: f.result() for f in done if f.result()})
        return out
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
