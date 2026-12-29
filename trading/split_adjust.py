"""trading/split_adjust.py — keep open paper trades right through a share split or bonus.

After a 1:2 split you hold twice the shares at half the price: nothing was lost. The trade's stored entry,
stop and quantity were never changed, so the halved price looked like a crash and closed the trade with a
huge false loss (audit 29 Dec 2026). Here the trade is rescaled once per split, on the ex-date:

  * sweep():       once a day over the open trades (alerts job, lab job). Yahoo only.
  * blocks_exit(): asked right before any automatic exit. Asks Yahoo and NSE; True = do not close now.

No Streamlit. The main app and the Lab both use it; each passes its own storage.
"""
from __future__ import annotations

import datetime as _dt
import json
import logging
import re
import time
import urllib.parse
import urllib.request
from typing import Callable, Dict, List, Optional, Tuple

_log = logging.getLogger(__name__)
_IST = _dt.timezone(_dt.timedelta(hours=5, minutes=30))

SAME_SPLIT_DAYS = 5      # two sources can date one split a day or so apart
WAIT_DAYS = 2            # an unexplained halving is held this long, then treated as a real fall
_CACHE_S = 20 * 60
_cache: Dict[tuple, tuple] = {}


def factor_from_text(purpose: str) -> Optional[float]:
    """New shares per old share from NSE's wording: "Bonus 1:2" = 1.5, "From Rs 10 To Rs 2" = 5."""
    low = str(purpose or "").lower()
    if "bonus" in low:
        m = re.search(r"(\d+)\s*:\s*(\d+)", low)
        return (int(m[1]) + int(m[2])) / int(m[2]) if m and int(m[1]) and int(m[2]) else None
    if "split" in low or "sub-division" in low:
        v = [float(x) for x in re.findall(r"(?:rs|re|₹)\.?\s*(\d+(?:\.\d+)?)", low)]
        return v[0] / v[1] if len(v) >= 2 and v[1] and v[0] != v[1] else None
    return None


def parse_yahoo_splits(doc: dict) -> Dict[_dt.date, float]:
    """{ex-date: new shares per old share} from a v8 chart reply asked with events=split."""
    out = {}
    for s in ((doc["chart"]["result"][0].get("events") or {}).get("splits") or {}).values():
        num, den = float(s.get("numerator") or 0), float(s.get("denominator") or 0)
        if num > 0 and den > 0 and num != den:
            out[_dt.datetime.fromtimestamp(int(s["date"]), _IST).date()] = num / den
    return out


def _yahoo(ticker: str) -> Dict[_dt.date, float]:
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(ticker)}"
           "?interval=1d&range=1y&events=split")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=8) as r:
        return parse_yahoo_splits(json.loads(r.read()))


def _nse(ticker: str) -> Optional[Dict[_dt.date, float]]:
    """None when NSE did not answer (it often refuses cloud servers)."""
    from data.nse_corp_info import _parse_exdate, get_corp_info
    info = get_corp_info(ticker.replace(".NS", ""))
    if not info:
        return None
    out = {}
    for it in (info.get("corporate_actions") or {}).get("data") or []:
        if not isinstance(it, dict):
            continue
        f = factor_from_text(it.get("purpose") or it.get("subject"))
        ex = _parse_exdate(it.get("exdate") or it.get("exDate") or "")
        if f and ex:
            out[ex.date()] = f
    return out


def splits_for(ticker: str, thorough: bool = False) -> Tuple[Dict[_dt.date, float], bool]:
    """({ex-date: factor} over the last year, True when every source asked has answered). thorough also asks
    NSE, which lists a split before its ex-date; Yahoo can be some hours late. Never raises."""
    key = (ticker, thorough)
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < _CACHE_S:
        return hit[1], True
    out, complete = {}, True
    try:
        out = _yahoo(ticker)
    except Exception as e:                                  # noqa: BLE001
        _log.info("split check: Yahoo failed for %s: %s", ticker, type(e).__name__)
        complete = False
    if thorough:
        try:
            nse = _nse(ticker)
        except Exception:                                   # noqa: BLE001
            nse = None
        complete = complete and nse is not None
        for ex, f in (nse or {}).items():
            if not any(abs((ex - d).days) <= SAME_SPLIT_DAYS for d in out):
                out[ex] = f
    if complete:
        _cache[key] = (time.time(), out)
    return out, complete


def _apply(store, trade: dict, today: _dt.date, splits: Dict[_dt.date, float]) -> bool:
    entered = _dt.date.fromisoformat(str(trade["timestamp"])[:10])
    done = False
    for ex, f in sorted(splits.items()):
        if not entered < ex <= today:      # bought on or after the ex-date: already in new shares
            continue
        if store.rescale_trade(int(trade["id"]), f, ex.isoformat(), SAME_SPLIT_DAYS):
            _log.info("trade #%s %s: %s new shares per old one from %s", trade["id"], trade["ticker"], f, ex)
            done = True
    return done


def apply_due(store, trade: dict, today: _dt.date, lookup: Optional[Callable] = None) -> bool:
    """Rescale one open trade for splits since it was bought. True when it changed."""
    return _apply(store, trade, today, (lookup or splits_for)(str(trade["ticker"]))[0])


def sweep(store, trades: List[dict], today: _dt.date, lookup: Optional[Callable] = None) -> List[str]:
    """apply_due over many trades; the tickers changed. Stops after three failed answers in a row, so a
    dead source cannot hold up the job. Never raises."""
    lookup, changed, fails = lookup or splits_for, [], 0
    for t in trades:
        try:
            splits, ok = lookup(str(t["ticker"]))
            fails = 0 if ok else fails + 1
            if _apply(store, t, today, splits):
                changed.append(str(t["ticker"]))
        except Exception as e:                              # noqa: BLE001
            _log.warning("split check of trade #%s failed: %s", t.get("id"), e)
        if fails >= 3:
            break
    return changed


def _num(x) -> float:
    try:
        v = float(x or 0)
    except (TypeError, ValueError):
        return 0.0
    return v if v == v else 0.0


def blocks_exit(store, trade: dict, exit_price: float, today: _dt.date, lookup: Optional[Callable] = None) -> bool:
    """True when an automatic exit must not go through now: a split explains the price (the trade has just
    been rescaled), or the price is far below the stop and the sources could not say why (at most
    WAIT_DAYS days). An ordinary stop-out is never held up. Never raises."""
    try:
        splits, complete = (lookup or splits_for)(str(trade["ticker"]), thorough=True)
        if _apply(store, trade, today, splits):
            return True
        sl, entry = _num(trade.get("sl")), _num(trade.get("price"))
        if complete or exit_price >= (0.75 * sl if sl else 0.6 * entry):
            return False
        key = f"split_wait:{int(trade['id'])}"
        first = store.kv_get(key)
        if not first:
            store.kv_set(key, today.isoformat())
            first = today.isoformat()
        return (today - _dt.date.fromisoformat(first)).days < WAIT_DAYS
    except Exception as e:                                  # noqa: BLE001
        _log.warning("split check before closing #%s failed: %s", trade.get("id"), e)
        return False
