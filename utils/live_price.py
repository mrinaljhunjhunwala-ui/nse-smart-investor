"""
utils/live_price.py — Real-time NSE equity prices.

Tier hierarchy (fastest → most reliable fallback):
  Relay:  Angel One quotes the price relay (scripts/price_relay.py, on a VM whose
           static IP Angel accepts) writes to KV live_quotes every ~20 s. Used only
           while NSE is open and the quote is ≤ RELAY_MAX_AGE_S (90 s) old; see
           relay_quotes(). Quotes carry "source": "angel-relay" and "as_of".
  Tier 0: Angel One SmartAPI  — true real-time LTP, no delay, official exchange feed.
           get_live_prices_batch() uses get_batch_quotes() (up to 50 symbols per HTTP
           call) so the entire portfolio/scanner resolves in 1–2 network round-trips
           instead of N parallel single-symbol calls that trip the rate limiter.
  NSE:    NSE's own service (data/nse_mcp.py), 1-3 min behind; the backup after Upstox.
  Tier 1: Yahoo Finance JSON API — direct HTTP, no library, works from cloud IPs.
           Returns regularMarketPrice which is live during market hours but can be
           15-min delayed outside them or when Yahoo throttles cloud IPs.
  Tier 2: NSE India official API — real-time but needs session cookies; may return
           403 from datacenter IPs (Streamlit Cloud included).
  Tier 3: Stooq EOD             — yesterday's close, never fails, last resort.

Root cause of previous price variance
──────────────────────────────────────
The old get_live_prices_batch() called get_live_quote() once per symbol inside a
ThreadPoolExecutor. Each call hit _get_token() (rate-limited at 1 req/s) + a quote
endpoint call with NO rate limit. With 8 workers and N stocks, Angel One received a
burst of N requests in a few seconds, responded with empty/error bodies, and every
symbol silently fell through to Yahoo's 15-min delayed regularMarketPrice — even
though Angel One credentials were perfectly valid.

Fix: batch path calls angel_fetcher.get_batch_quotes() which sends all symbols in
a single "mode=FULL, exchangeTokens={NSE: [tok1,tok2,...]}" POST (max 50 per call).
Token lookup is the only sequential step (still rate-limited); the quote fetch itself
is one round-trip per 50 symbols. Symbols not resolved by Angel One fall back to the
per-symbol Yahoo → NSE → Stooq chain.

FIX LP1 — get_live_prices_batch()'s fallback ThreadPoolExecutor used a flat
20-second `wait(timeout=20)` regardless of how many symbols needed the
fallback chain. Each fallback call can take up to ~24s in the worst case
(Yahoo's 8s timeout + NSE's 6s + Stooq's 10s, tried sequentially when all
three fail). With max_workers=8, any remaining list bigger than 8 needs
multiple sequential "rounds" through the pool — e.g. 20 remaining symbols
needs ceil(20/8)=3 rounds, up to ~72s worst case — but the old code only
ever waited 20s total, then silently abandoned everything still running:
those symbols' results were never collected and just stayed None. This is
exactly the scenario this fallback path exists for (Angel One Tier-0 not
covering a chunk of symbols — circuit breaker tripped, new listings, BSE-
only names), so it tended to fail precisely when it mattered most. Fixed by
scaling the wait to the actual workload (bounded so one bad batch can't hang
the page indefinitely) and logging — not silently dropping — anything still
outstanding when the wait ends.
"""

from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
import urllib.parse
import urllib.request
from typing import Dict, List, Optional

_log = logging.getLogger("live_price")


# ─── Yahoo Finance direct quote API ─────────────────────────────────────────

def _vwap_from_bars(result: dict) -> dict:
    """{"vwap": float} from a Yahoo chart result's intraday bars, or {}.

    Typical price (H+L+C)/3 weighted by bar volume; bars with a missing
    field or zero volume are skipped. Empty when no volume traded.
    """
    try:
        q = result["indicators"]["quote"][0]
        num = den = 0.0
        for h, lo, c, v in zip(q.get("high") or [], q.get("low") or [],
                               q.get("close") or [], q.get("volume") or []):
            if None in (h, lo, c, v) or not v:
                continue
            num += (h + lo + c) / 3.0 * v
            den += v
        return {"vwap": num / den} if den > 0 else {}
    except (KeyError, IndexError, TypeError):
        return {}


def _quote_time_fields(ts, now=None) -> dict:
    """{"as_of": ISO time in IST[, "eod": True]} for a quote's epoch timestamp.

    Yahoo keeps serving the last traded price of a suspended / halted stock, so
    a days-old price used to read as live. A quote dated before the last
    completed NSE session is marked "eod" (end-of-day, not live). Returns {}
    when the timestamp is missing or unreadable; never raises."""
    try:
        import datetime as _dt
        t = _dt.datetime.fromtimestamp(float(ts), tz=_dt.timezone.utc).astimezone(
            _dt.timezone(_dt.timedelta(hours=5, minutes=30)))
        out = {"as_of": t.isoformat(timespec="seconds")}
        try:
            from data.price_store import last_completed_session
            if t.date() < last_completed_session(now):
                out["eod"] = True
        except Exception as e:                                  # noqa: BLE001
            _log.debug("quote age check skipped: %s", e)
        return out
    except Exception:                                           # noqa: BLE001
        return {}


def quote_is_live(q: Optional[dict]) -> bool:
    """False for no quote or one flagged end-of-day ("eod"); use this before
    showing a "live" badge. Tiers that carry no quote time count as live."""
    return bool(q) and not q.get("eod")


def _yahoo_json_quote(ticker_ns: str) -> Optional[dict]:
    """
    Fetch live quote from Yahoo Finance JSON endpoint.
    Uses cookie+crumb session (required since mid-2024).
    Returns dict with 'price', 'prev_close' (plus 'as_of', the quote time in
    IST, and 'eod': True when that time is before the last completed NSE
    session), or None on failure.

    Note: regularMarketPrice is the last traded price during market hours.
    Outside hours it reflects the closing price of the last session — this
    is correct behaviour, not a delay. The 15-min delay only appears when
    Yahoo throttles requests from datacenter IPs; Angel One Tier 0 bypasses
    this entirely during market hours.
    """
    try:
        from data.fetcher import _get_yf_crumb
        _opener, _crumb = _get_yf_crumb()
        _crumb_qs = f"&crumb={urllib.parse.quote(_crumb)}" if _crumb else ""

        url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker_ns}"
               f"?interval=1m&range=1d&includePrePost=false{_crumb_qs}")
        req = urllib.request.Request(url, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
            "Accept": "application/json",
        })
        with _opener.open(req, timeout=8) as r:
            data = json.loads(r.read())

        meta = data["chart"]["result"][0]["meta"]
        price      = meta.get("regularMarketPrice")
        prev_close = meta.get("previousClose") or meta.get("chartPreviousClose")
        volume     = meta.get("regularMarketVolume")

        if price and float(price) > 0 and not math.isnan(float(price)):
            out = {"price": float(price)}
            if prev_close:          # missing -> omitted, so _normalise gives chg_pct=None
                out["prev_close"] = float(prev_close)
            if volume:
                out["volume"] = int(volume)
            # Session range + VWAP (Live Ticker table). The range comes from
            # the chart meta; VWAP is volume-weighted typical price over the
            # 1-minute bars this request already returned. Both optional.
            _hi, _lo = meta.get("regularMarketDayHigh"), meta.get("regularMarketDayLow")
            if _hi and _lo:
                out["high"], out["low"] = float(_hi), float(_lo)
            out.update(_vwap_from_bars(data["chart"]["result"][0]))
            out.update(_quote_time_fields(meta.get("regularMarketTime")))
            return out
    except Exception as e:
        _log.debug("yahoo JSON quote failed for %s: %s", ticker_ns, e)
    return None


# ─── NSE India session (cookie-based, real-time) ────────────────────────────

_nse_session = None
_nse_session_ts: float = 0.0
_NSE_SESSION_TTL = 300


def _get_nse_session():
    global _nse_session, _nse_session_ts
    if _nse_session is None or (time.time() - _nse_session_ts) > _NSE_SESSION_TTL:
        import requests
        s = requests.Session()
        s.headers.update({
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 Chrome/124.0.0.0 Safari/537.36"
            ),
            "Referer": "https://www.nseindia.com/",
        })
        try:
            s.get("https://www.nseindia.com/", timeout=6)
        except Exception as e:
            _log.debug("NSE session warm-up failed: %s", e)
        _nse_session = s
        _nse_session_ts = time.time()
    return _nse_session


def _nse_live_price(symbol: str) -> Optional[dict]:
    """NSE India official API — real-time, needs fresh session cookies."""
    try:
        session = _get_nse_session()
        url = f"https://www.nseindia.com/api/quote-equity?symbol={urllib.parse.quote(symbol.upper(), safe='')}"
        resp = session.get(url, timeout=6)
        if resp.status_code != 200:
            return None
        data = resp.json()
        pi = data.get("priceInfo", {})
        price = pi.get("lastPrice") or pi.get("close")
        prev  = pi.get("previousClose") or pi.get("close")
        if price:
            out = {"price": float(price)}
            if prev:
                out["prev_close"] = float(prev)
            try:
                vol = data.get("marketDeptOrderBook", {}).get("tradeInfo", {}).get("totalTradedVolume")
                if vol:
                    out["volume"] = int(vol)
            except Exception:
                pass
            return out
    except Exception as e:
        _log.debug("NSE live price failed for %s: %s", symbol, e)
    return None


# ─── Stooq EOD fallback ──────────────────────────────────────────────────────

def _stooq_eod_price(ticker_ns: str) -> Optional[dict]:
    """Last EOD close from Stooq — never rate-limited, works everywhere."""
    try:
        import io
        import datetime
        import pandas as pd
        from data.fetcher import _stooq_enabled
        if not _stooq_enabled():
            # Same switch as the history tier (FIX STOOQ-OFF): stooq.com has
            # answered every script request with a browser-check page since
            # 2026-09-06, so this tier only added a round-trip of up to 10 s
            # per symbol whenever the tiers above had already failed.
            return None
        sym = ticker_ns.lower()
        end   = datetime.date.today()
        start = end - datetime.timedelta(days=7)
        url = (f"https://stooq.com/q/d/l/?s={sym}"
               f"&d1={start.strftime('%Y%m%d')}&d2={end.strftime('%Y%m%d')}&i=d")
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=10) as r:
            raw = r.read().decode()
        if len(raw) < 60 or "No data" in raw:
            return None
        df = pd.read_csv(io.StringIO(raw))
        df.columns = [c.strip().title() for c in df.columns]
        df = df.dropna(subset=["Close"])
        if df.empty:
            return None
        df = df.sort_values("Date")
        price = float(df["Close"].iloc[-1])
        out = {"price": price}
        if len(df) > 1:
            out["prev_close"] = float(df["Close"].iloc[-2])
        if "Volume" in df.columns:
            try:
                vol = df["Volume"].iloc[-1]
                if vol == vol:  # not NaN
                    out["volume"] = int(vol)
            except Exception:
                pass
        return out
    except Exception as e:
        _log.debug("Stooq EOD price failed for %s: %s", ticker_ns, e)
        return None


# ─── Is a quote recent enough to close a trade on? ──────────────────────────

CLOSE_MAX_AGE_S = 300


def recent_enough(q: Optional[dict], max_age_s: float = CLOSE_MAX_AGE_S, now=None) -> bool:
    """False for no quote, an end-of-day one, or one whose own time is more than
    max_age_s old (or unreadable). Tiers that carry no quote time count as recent."""
    if not q or q.get("eod"):
        return False
    if not q.get("as_of"):
        return True
    try:
        import datetime as _dt
        ist = _dt.timezone(_dt.timedelta(hours=5, minutes=30))
        seen = _dt.datetime.fromisoformat(str(q["as_of"]).replace("Z", "+00:00"))
        if seen.tzinfo is None:
            seen = seen.replace(tzinfo=ist)
        return ((now or _dt.datetime.now(ist)) - seen).total_seconds() <= max_age_s
    except (TypeError, ValueError):
        return False


def feed_status() -> str:
    """One line saying which live price sources answer right now (one quote asked of each)."""
    from data import nse_mcp
    if _upstox_quotes(["RELIANCE.NS"]).get("RELIANCE.NS"):
        up = "working"
    else:
        from data import upstox_fetcher
        up = "not answering" if upstox_fetcher.is_configured() else "no key set up"
    nse = "working" if nse_mcp.get_quote("RELIANCE") else "not answering"
    return f"Live price check: Upstox {up} · NSE backup {nse}"


# ─── Internal: build a normalised quote dict ─────────────────────────────────

def _usable(q: Optional[dict]) -> bool:
    """A tier's answer counts only with a finite price above zero. A NaN / 0 /
    None "price" (NSE sends null fields pre-open, Stooq a NaN close) used to be
    truthy enough to be returned, so the remaining tiers never ran."""
    try:
        p = float((q or {}).get("price"))
    except (TypeError, ValueError):
        return False
    return math.isfinite(p) and p > 0


def _normalise(q: dict) -> dict:
    """Add chg_pct to a raw {price, prev_close[, volume]} dict.

    FIX VOL1: passes through an optional "volume" key from whichever tier
    supplied it (Yahoo's regularMarketVolume, NSE's totalTradedVolume, or
    Stooq's daily Volume column) so callers get best-effort qty-traded data
    even when Angel One (the only tier with guaranteed real-time volume)
    isn't the source. Omitted entirely if no tier provided one — callers
    must .get("volume") defensively, never index it directly.
    """
    p  = float(q["price"])
    try:
        pc = float(q.get("prev_close") or 0)
    except (TypeError, ValueError):
        pc = 0.0
    known = math.isfinite(pc) and pc > 0
    out = {
        "price":      p,
        "prev_close": pc if known else p,
        # No previous close = unknown change (None), not a fake 0.00%.
        "chg_pct":    (p / pc - 1) * 100 if known else None,
    }
    if q.get("volume"):
        out["volume"] = int(q["volume"])
    # Optional session fields (Yahoo tier only); omitted when absent.
    for _k in ("high", "low", "vwap"):
        if q.get(_k):
            out[_k] = float(q[_k])
    # Quote time and the end-of-day flag (Yahoo tier; see _quote_time_fields).
    if q.get("as_of"):
        out["as_of"] = q["as_of"]
    if q.get("eod"):
        out["eod"] = True
    return out


# ─── Relay tier: Angel One quotes written by scripts/price_relay.py ──────────
#
# Angel One refuses calls from Streamlit Cloud / GitHub Actions (the SmartAPI app
# is locked to registered static IPs), so a relay on a VM with a registered IP
# writes one KV document, live_quotes (user _system), every ~20 s in market
# hours. This tier reads it once per RELAY_CACHE_TTL_S per process (shared by
# every symbol and thread) and serves a quote only while NSE is open and the
# quote is at most RELAY_MAX_AGE_S old; anything else falls through to the tiers
# below unchanged. A missing document / unreachable database is cached for a
# minute, so a relay that was never set up costs one quiet read a minute.

_RELAY_KEY = "live_quotes"
_RELAY_SOURCE = "angel-relay"
_relay_lock = threading.Lock()
_relay_cache: dict = {"at": None, "doc": None}


def _relay_env(name: str, default: float) -> float:
    try:
        v = float(os.environ.get(name, "") or default)
        return v if v >= 0 else default
    except ValueError:
        return default


def _ist_now():
    import datetime as _dt
    return _dt.datetime.now(_dt.timezone(_dt.timedelta(hours=5, minutes=30)))


def _relay_market_open(now=None) -> bool:
    """NSE regular session (09:15-15:30 IST on a trading day). Pure: no Streamlit."""
    import datetime as _dt
    n = now or _ist_now()
    try:
        from utils.nse_holidays import is_trading_day
        if not is_trading_day(n.date()):
            return False
    except Exception:                                           # noqa: BLE001
        if n.weekday() >= 5:
            return False
    return _dt.time(9, 15) <= n.time() <= _dt.time(15, 30)


def _relay_doc() -> Optional[dict]:
    """The relay document, read at most once per TTL per process. None when absent."""
    now = time.monotonic()
    with _relay_lock:      # held across the read: concurrent callers share one DB read
        at, doc = _relay_cache["at"], _relay_cache["doc"]
        ttl = _relay_env("RELAY_CACHE_TTL_S", 10) if doc is not None else 60.0
        if at is not None and now - at < ttl:
            return doc
        doc = None
        try:
            import trade_store as _ts
            raw = _ts.kv_get(_RELAY_KEY, None, user_id="_system")
            if isinstance(raw, dict) and isinstance(raw.get("quotes"), dict):
                doc = raw
        except Exception as e:                                  # noqa: BLE001
            _log.debug("relay quotes unreadable: %s", e)
        _relay_cache["at"], _relay_cache["doc"] = now, doc
        return doc


def _reset_relay_cache() -> None:
    with _relay_lock:
        _relay_cache["at"], _relay_cache["doc"] = None, None


def _relay_doc_epoch(doc: dict) -> Optional[float]:
    try:
        import datetime as _dt
        t = _dt.datetime.fromisoformat(str(doc.get("ts")).replace("Z", "+00:00"))
        if t.tzinfo is None:
            t = t.replace(tzinfo=_dt.timezone.utc)
        return t.timestamp()
    except Exception:                                           # noqa: BLE001
        return None


def relay_quotes(symbols: List[str], now=None) -> Dict[str, dict]:
    """{symbol: normalised quote} for the symbols the relay has fresh, else {}.

    Quotes carry "source": "angel-relay" and "as_of" (IST ISO time of the
    fetch). Never raises; .BO symbols are never served (the relay quotes NSE)."""
    try:
        now = now or _ist_now()
        if not symbols or not _relay_market_open(now):
            return {}
        doc = _relay_doc()
        if not doc:
            return {}
        max_age = _relay_env("RELAY_MAX_AGE_S", 90)
        now_ep = now.timestamp()
        doc_ep = _relay_doc_epoch(doc)
        quotes = doc["quotes"]
        import datetime as _dt
        out: Dict[str, dict] = {}
        for sym in symbols:
            s = str(sym).strip().upper()
            if s.endswith(".BO"):
                continue
            q = quotes.get(s[:-3] if s.endswith(".NS") else s)
            if not isinstance(q, dict):
                continue
            try:
                ts = float(q.get("ts") or doc_ep)
                price = float(q.get("ltp"))
                prev = float(q.get("prev_close") or 0)
            except (TypeError, ValueError):
                continue
            if not (math.isfinite(price) and price > 0) or not (0 <= now_ep - ts <= max_age):
                continue
            known = math.isfinite(prev) and prev > 0
            row = {
                "price": price, "prev_close": prev if known else price,
                "chg_pct": (price / prev - 1) * 100 if known else None,
                "source": _RELAY_SOURCE,
                "as_of": _dt.datetime.fromtimestamp(ts, _dt.timezone(_dt.timedelta(hours=5, minutes=30)))
                                    .isoformat(timespec="seconds"),
            }
            try:
                if q.get("volume"):
                    row["volume"] = int(q["volume"])
            except (TypeError, ValueError):
                pass
            out[sym] = row
        return out
    except Exception as e:                                      # noqa: BLE001
        _log.debug("relay tier skipped: %s", e)
        return {}


def relay_source_label(quotes, now=None) -> Optional[str]:
    """'live (Angel via relay, 12 s ago)' when any quote in ``quotes`` (dict values or an
    iterable of quote dicts) came from the relay, else None. Age = the newest such quote."""
    try:
        import datetime as _dt
        items = quotes.values() if isinstance(quotes, dict) else quotes
        times = [_dt.datetime.fromisoformat(q["as_of"]) for q in items
                 if isinstance(q, dict) and q.get("source") == _RELAY_SOURCE and q.get("as_of")]
        if not times:
            return None
        age = max(0, int(((now or _ist_now()) - max(times)).total_seconds()))
        return f"live (Angel via relay, {age} s ago)"
    except Exception:                                           # noqa: BLE001
        return None


# ─── Upstox tier (data/upstox_fetcher.py) ───────────────────────────────────

def _upstox_quotes(symbols: List[str]) -> Dict[str, dict]:
    """{symbol: quote} from Upstox for usable answers; {} (no call at all) when no
    token is configured. Quotes carry "source": "upstox". Never raises."""
    try:
        from data import upstox_fetcher as _up
        if not symbols or not _up.is_configured():
            return {}
        return {s: q for s, q in _up.get_batch_quotes(list(symbols)).items() if _usable(q)}
    except Exception as e:
        _log.debug("upstox tier skipped: %s", e)
        return {}


# ─── Public interface ────────────────────────────────────────────────────────

def get_live_price(symbol: str) -> Optional[float]:
    """
    Get current price for a single NSE symbol.
    Returns float or None.
    """
    q = get_live_quote(symbol)
    return q["price"] if q else None


def get_live_quote(symbol: str) -> Optional[dict]:
    """
    Get price + prev_close dict for one NSE symbol.
    Returns {"price": float, "prev_close": float, "chg_pct": float} or None.

    For fetching multiple symbols at once, prefer get_live_prices_batch() —
    it resolves the whole list in 1-2 Angel One round-trips instead of N.

    Priority:
      Tier 0: Angel One SmartAPI (real-time, if credentials configured)
      Tier 1: Yahoo Finance direct JSON (live during market hours)
      Tier 2: NSE India official API (real-time, may fail on cloud)
      Tier 3: Stooq EOD (yesterday's close — always works)
    """
    clean_ns = (symbol if symbol.endswith(".NS") else f"{symbol}.NS")
    clean    = symbol.replace(".NS", "").upper()

    # Upstox tier (only when an analytics token is configured; else no call).
    _uq = _upstox_quotes([symbol]).get(symbol)
    if _uq:
        return _uq

    # Relay tier: fresh Angel One quote from scripts/price_relay.py, if any.
    _rq = relay_quotes([symbol]).get(symbol)
    if _rq:
        return _rq

    # Tier 0: Angel One (real-time, true LTP)
    try:
        from data.angel_fetcher import get_full_quote as _ao_full_quote, is_configured as _ao_ok
        if _ao_ok():
            q = _ao_full_quote(clean_ns)
            if _usable(q):
                # FIX VOL1: get_full_quote (not the stripped get_live_quote
                # wrapper) so this single-symbol path carries "volume"
                # through just like get_live_prices_batch's Angel One tier
                # already does — previously this path silently dropped it.
                out = {
                    "price":      q["price"],
                    "prev_close": q["prev_close"],
                    "chg_pct":    q["chg_pct"],
                }
                if q.get("volume"):
                    out["volume"] = q["volume"]
                return out
    except Exception as e:
        _log.debug("Angel One live quote failed for %s: %s", clean_ns, e)

    # NSE's own service: the backup after Upstox (and Angel, when it answers).
    from data import nse_mcp
    q = nse_mcp.get_quote(symbol)
    if _usable(q):
        return q

    # Tiers 1–3: fallbacks
    for fetch_fn, arg in [
        (_yahoo_json_quote, clean_ns),
        (_nse_live_price,   clean),
        (_stooq_eod_price,  clean_ns),
    ]:
        q = fetch_fn(arg)
        if _usable(q):
            return _normalise(q)

    _log.warning("all live-price tiers failed for %s — no quote available", symbol)
    return None


def get_live_prices_batch(
    symbols: List[str],
    max_workers: int = 8,
    max_wait_seconds: Optional[float] = None,
) -> Dict[str, Optional[dict]]:
    """
    Fetch live quotes for multiple symbols.
    Returns {symbol: {"price", "prev_close", "chg_pct"} or None}

    Batch strategy
    ──────────────
    Tier 0 (Angel One): calls get_batch_quotes() which groups all symbols into
    50-symbol bulk POST requests.  The entire list resolves in ceil(N/50) round-
    trips — typically 1 for a portfolio, 2–3 for a 100-stock screener scan.
    This replaces the old approach of N parallel get_live_quote() calls which
    saturated Angel One's rate limiter and caused silent fallthrough to Yahoo.

    Any symbol that Angel One returns None for (not configured, circuit breaker
    tripped, delisted, BSE-only stock) falls back to the per-symbol Yahoo →
    NSE → Stooq chain via a thread pool.

    FIX LP1: the fallback wait is now sized to the actual remaining workload
    (each fetch_fn already self-bounds to 6-10s per call, ~24s worst case per
    symbol across all 3 tiers) instead of a flat 20s that silently truncated
    anything past the first round of max_workers symbols. See module docstring.

    FIX LP2 — max_wait_seconds: LP1's scaled wait (rounds * 26 + 4, capped at
    120s) is appropriate for a background scan page (Smart Screener, Tomorrow's
    Watchlist) where the person expects a scan to take a while and the page
    has nothing else competing for that time. It is NOT appropriate for
    dashboard/shared/nav.py's sidebar, which calls this on every single page
    load — with Angel One not configured (is_configured() fails instantly,
    with no network call, so EVERY symbol falls into this fallback path) and
    Yahoo/NSE/Stooq degraded (as commonly happens on Streamlit Cloud's shared
    IPs — see live_price.py's own module docstring on cloud-IP blocking), a
    12-ticker watchlist alone could block the sidebar — and therefore every
    page in the app — for up to 56 seconds, and a 20-ticker list up to 82s.
    max_wait_seconds lets latency-sensitive callers opt into a hard, low
    ceiling instead. It only ever shortens the wait (via min()), never
    lengthens it, so passing nothing at all preserves the exact previous
    behavior for existing callers (e.g. scanner pages) — nothing changes for
    them. Symbols still outstanding when the (shorter) wait ends are logged
    and returned as None, same graceful-degradation path as before; the
    person just sees "price unavailable, refresh to retry" instead of a
    frozen page for the better part of a minute.
    """
    if not symbols:
        return {}

    results: Dict[str, Optional[dict]] = {s: None for s in symbols}
    remaining: List[str] = list(symbols)

    # ── Upstox tier: only when an analytics token is configured ─────────────
    _up = _upstox_quotes(remaining)
    if _up:
        results.update(_up)
        remaining = [s for s in remaining if s not in _up]
        if not remaining:
            return results

    # ── Relay tier: one shared KV read serves every fresh symbol ────────────
    _relay = relay_quotes(remaining)
    if _relay:
        results.update(_relay)
        remaining = [s for s in remaining if s not in _relay]
        if not remaining:
            return results

    # ── Tier 0: Angel One bulk batch ────────────────────────────────────────
    try:
        from data.angel_fetcher import get_batch_quotes as _ao_batch, is_configured as _ao_ok
        if _ao_ok():
            ao_results = _ao_batch(remaining)
            resolved: List[str] = []
            for sym, q in ao_results.items():
                if _usable(q):
                    # angel_fetcher returns a full dict including chg_pct
                    results[sym] = q
                    resolved.append(sym)
            remaining = [s for s in remaining if s not in resolved]
            if resolved:
                _log.debug(
                    "live_prices_batch: Angel One resolved %d/%d symbols",
                    len(resolved), len(symbols),
                )
    except Exception as e:
        _log.debug("live_prices_batch: Angel One batch failed: %s — falling back per-symbol", e)

    # ── NSE's own service: the backup before Yahoo ──────────────────────────
    if remaining:
        from data import nse_mcp
        _started = time.monotonic()
        _nse = nse_mcp.get_batch_quotes(
            remaining, max_wait_s=60.0 if max_wait_seconds is None else max_wait_seconds)
        results.update(_nse)
        remaining = [s for s in remaining if s not in _nse]
        if max_wait_seconds is not None:
            max_wait_seconds = max(1.0, max_wait_seconds - (time.monotonic() - _started))

    # ── Tiers 1–3: per-symbol fallback for anything Angel One missed ─────────
    if not remaining:
        return results

    from concurrent.futures import ThreadPoolExecutor, wait as _wait

    def _fallback(sym: str) -> tuple:
        clean_ns = sym if sym.endswith(".NS") else f"{sym}.NS"
        clean    = sym.replace(".NS", "").upper()
        for fetch_fn, arg in [
            (_yahoo_json_quote, clean_ns),
            (_nse_live_price,   clean),
            (_stooq_eod_price,  clean_ns),
        ]:
            q = fetch_fn(arg)
            if _usable(q):
                return sym, _normalise(q)
        _log.warning("all live-price tiers failed for %s — no quote available", sym)
        return sym, None

    # FIX LP1: scale the wait to the real workload instead of a flat 20s.
    # Worst case per symbol is ~24s (Yahoo 8s + NSE 6s + Stooq 10s, all
    # failing in sequence). With max_workers concurrent slots, N remaining
    # symbols need ceil(N / max_workers) sequential "rounds" through the
    # pool. Capped at 120s so one pathological batch can't hang the page
    # indefinitely — anything still outstanding past that is logged
    # (not silently dropped) and returns None, same as a genuine failure.
    #
    # FIX LP2: max_wait_seconds (when passed) tightens this further — see
    # the docstring above. min() means it can only shorten the wait.
    rounds       = math.ceil(len(remaining) / max_workers)
    wait_timeout = min(120, rounds * 26 + 4)
    if max_wait_seconds is not None:
        wait_timeout = min(wait_timeout, max_wait_seconds)

    pool = ThreadPoolExecutor(max_workers=max_workers)
    try:
        futs = {pool.submit(_fallback, sym): sym for sym in remaining}
        done, not_done = _wait(list(futs.keys()), timeout=wait_timeout)
        for fut in done:
            try:
                sym, val = fut.result(timeout=0)
                results[sym] = val
            except Exception as e:
                _log.debug("fallback quote worker failed: %s", e)
        if not_done:
            pending_syms = [futs[f] for f in not_done]
            _log.warning(
                "live_prices_batch: %d/%d fallback lookups still running after "
                "%.0fs wait — returning None for them (first 10: %s)",
                len(not_done), len(futs), wait_timeout, ", ".join(pending_syms[:10]),
            )
    finally:
        # FIX LP3 — this was `pool.shutdown(wait=False)`, which returns
        # immediately but does NOT stop the work. Futures that were submitted
        # and are still QUEUED keep getting picked up and executed by the
        # worker threads long after this function has returned its results.
        #
        # That is the common case, not the rare one: max_workers is 8, so a
        # 50-symbol scan queues 42 tasks behind the first 8. When the wait
        # above expires, those 42 are abandoned as far as the caller is
        # concerned — their results are thrown away — but each one still runs
        # the full Yahoo(8s) → NSE(6s) → Stooq(10s) fallback chain. The pool
        # keeps burning threads and sockets on answers nobody will read, on
        # every page load that hits the timeout, competing with the next
        # page's fetches. The worker threads are also non-daemon, so the
        # interpreter joins them at exit.
        #
        # cancel_futures=True (Python 3.9+) drops everything not yet started —
        # the large majority. Already-running tasks can't be interrupted and
        # still finish, bounded by their own per-tier timeouts.
        #
        # This was also what made tests/test_pages_smoke.py pathological:
        # 13_analyze_stock.py resolves ~50 Nifty quotes, its leftover queued
        # tasks outlived the test, and once the per-test socket block was torn
        # down they escaped into REAL network calls with real multi-second
        # timeouts. That one page test took 7,754s (2h9m) in a full-suite run
        # versus ~60s in isolation, which is what pushed the CI suite (20-minute
        # budget) to 3h11m.
        pool.shutdown(wait=False, cancel_futures=True)

    return results
