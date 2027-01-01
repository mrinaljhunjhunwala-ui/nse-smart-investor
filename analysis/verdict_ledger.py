"""
analysis/verdict_ledger.py — persist every FinalVerdict the model emits,
compute forward returns later, and answer "is this system actually right?"

Why this exists
───────────────
The whole point of building a scoring system is to know, later, whether it
worked. Without a ledger, every day's verdict is thrown away and the app
becomes a beautiful opinion machine with no accountability. With a ledger:

  * VERDICT CALIBRATION — for every BUY/STRONG BUY/WATCH/HOLD/AVOID we
    emitted, what did the stock actually do over the next 1d / 5d / 20d /
    60d / 250d? Also relative to NIFTY (alpha) so we don't take credit for
    market-wide moves. And by conviction bucket, so we can plot a real
    calibration curve (higher conviction → higher realised return, or is it
    flat noise?).

  * SHADOW TRADES — every STRONG BUY / BUY the model emits gets recorded
    with source='shadow_auto', whether or not the user paper-traded it.
    Three months later we can look back and see which winners we skipped —
    the single most useful piece of information for improving discipline.

Design
──────
  * Storage: two new tables (verdict_log, verdict_forward_returns) inside
    the SAME database trade_store.py already manages (SQLite locally,
    Postgres on Streamlit Cloud when DATABASE_URL is set). We reuse
    trade_store's connection pool and _q() placeholder translation so both
    backends work without duplicating code. This is deliberate — the ledger
    is EXACTLY as durable as the paper-trade store, no more, no less.

  * De-duplication: UNIQUE(logged_date, ticker, horizon, source) means the
    same ticker viewed 20 times on the same day yields ONE log row per
    horizon per source. The dashboard visit count is not information.

  * Forward returns are computed lazily: nightly by tools/backfill_ledger.py
    (refresh-eod-data workflow) and on Calibration-page load. We scan
    for log entries whose forward-return columns are still None and enough
    calendar days have elapsed, then batch-fetch OHLCV via the existing
    data.fetcher.fetch_single (Stooq → Yahoo fallback — zero new data
    sources). Prices are stored so we never re-fetch the same one.

  * NIFTY benchmark: we log ^NSEI's price at the same time and compute
    forward returns for it too, so every ticker return can be paired with
    its alpha (ret_ticker - ret_nifty). A verdict that made +5% while the
    index made +6% is a losing call — the ledger records that honestly.

  * No new dependencies. Uses trade_store, pandas, and the existing fetcher.
"""
from __future__ import annotations

import datetime as _dt
import logging
import time
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import numpy as np
import pandas as pd

import trade_store as _store
from utils.nse_holidays import NSE_HOLIDAYS, is_trading_day
from utils.sql import read_sql_df

_log = logging.getLogger("analysis.verdict_ledger")

# ── Horizons we track, in TRADING days (sessions). Short-term validation
# (1, 5 sessions), ~1 month (20), ~1 quarter (60), ~1 year (250).
#
# FIX LEDGER-TD (2026-09-24) — these used to be added as CALENDAR days
# (logged + timedelta(days=h)) while the UI labelled them like trading
# periods, so "20d (1 mo)" was really ~14 sessions and "250d (~1 yr)" was
# ~8 months. Targets are now logged_date + h NSE sessions (weekends and
# utils.nse_holidays skipped; years not yet in that calendar fall back to
# weekdays, and _find_bar's "first bar on-or-after" absorbs any miss).
# Rows back-filled before this fix keep their calendar-day values.
HORIZONS_DAYS = (1, 5, 20, 60, 250)
NIFTY_BENCH = "^NSEI"


_NSE_BDAY = pd.offsets.CustomBusinessDay(holidays=sorted(NSE_HOLIDAYS))


def horizon_target_date(logged: _dt.date, h: int) -> _dt.date:
    """logged_date + h NSE sessions (weekends and NSE holidays skipped —
    plain BDay counted a holiday as a session, ending the window a day early)."""
    return (pd.Timestamp(logged) + _NSE_BDAY * int(h)).date()


# ── Session dating (FIX LEDGER-IST, 2026-09-27) ──────────────────────────────
# logged_date used to be the SERVER's wall-clock date. Streamlit Cloud runs on
# UTC, so a scan between 00:00 and 05:30 IST was dated the previous day — and
# even an IST wall-clock date is wrong before the open: a scan at 08:00 IST
# prices off the PREVIOUS session's close. logged_date is now the NSE session
# the entry price belongs to — weekends and NSE holidays (utils.nse_holidays)
# roll back to the previous trading day.
_IST = _dt.timezone(_dt.timedelta(hours=5, minutes=30))
_NSE_OPEN = _dt.time(9, 15)
_NSE_CLOSE = _dt.time(15, 30)


def _now_ist() -> _dt.datetime:
    return _dt.datetime.now(_IST)


def _prev_session(d: _dt.date) -> _dt.date:
    d -= _dt.timedelta(days=1)
    while not is_trading_day(d):
        d -= _dt.timedelta(days=1)
    return d


def session_date(now: Optional[_dt.datetime] = None) -> _dt.date:
    """The NSE session whose prices a scan run at `now` sees: today (IST) once
    the market has opened on a trading day, else the previous trading day."""
    n = (now or _now_ist()).astimezone(_IST)
    d = n.date()
    if is_trading_day(d) and n.time() >= _NSE_OPEN:
        return d
    return _prev_session(d)


def last_closed_session(now: Optional[_dt.datetime] = None) -> _dt.date:
    """Most recent session whose closing bar is final. Forward-return targets
    after this date aren't reached yet (a same-day target during market hours
    would otherwise read an intraday, still-moving bar)."""
    n = (now or _now_ist()).astimezone(_IST)
    d = n.date()
    if is_trading_day(d) and n.time() >= _NSE_CLOSE:
        return d
    return _prev_session(d)

_schema_ready_for: Optional[str] = None


# ─────────────────────────────────────────────────────────────────────────────
# Schema
# ─────────────────────────────────────────────────────────────────────────────

def _db_key() -> str:
    return _store._database_url() or _store._SQLITE_PATH


def ensure_schema() -> None:
    """Create verdict_log + verdict_forward_returns if absent. Idempotent."""
    global _schema_ready_for
    key = _db_key()
    if _schema_ready_for == key:
        return

    is_pg = _store._is_pg()
    pk_line = "id SERIAL PRIMARY KEY" if is_pg else "id INTEGER PRIMARY KEY AUTOINCREMENT"
    real = "DOUBLE PRECISION" if is_pg else "REAL"
    integer = "INTEGER" if is_pg else "INTEGER"

    with _store._get_conn() as conn:
        cur = conn.cursor()
        cur.execute(f"""
            CREATE TABLE IF NOT EXISTS verdict_log (
                {pk_line},
                logged_at         TEXT     NOT NULL,
                logged_date       TEXT     NOT NULL,
                ticker            TEXT     NOT NULL,
                entry_price       {real},
                verdict           TEXT,
                conviction        {integer},
                confidence        TEXT,
                horizon           TEXT,
                composite_score   {real},
                composite_action  TEXT,
                tqs               {real},
                valuation_posture TEXT,
                thesis_verdict    TEXT,
                thesis_score      {integer},
                quality_score     {real},
                quality_flags     TEXT,
                limiting_gate     TEXT,
                primary_reason    TEXT,
                source            TEXT     NOT NULL
            )
        """)
        cur.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS ux_verdict_log_daily
            ON verdict_log(logged_date, ticker, horizon, source)
        """)
        cur.execute("""
            CREATE INDEX IF NOT EXISTS ix_verdict_log_ticker
            ON verdict_log(ticker)
        """)
        # Signal-tag ledger — one row per (verdict_log_id, tag). Lets us grade
        # each individual sub-signal (RSI oversold, volume surge, BullEngulfing
        # pattern, tech_high bucket…) independently of the verdict label, with
        # its own Wilson-lower win rate and mean forward return.
        cur.execute(f"""
            CREATE TABLE IF NOT EXISTS verdict_signal_tags (
                verdict_log_id {integer} NOT NULL,
                tag            TEXT      NOT NULL,
                PRIMARY KEY (verdict_log_id, tag)
            )
        """)
        cur.execute("""
            CREATE INDEX IF NOT EXISTS ix_verdict_signal_tags_tag
            ON verdict_signal_tags(tag)
        """)
        cur.execute(f"""
            CREATE TABLE IF NOT EXISTS verdict_forward_returns (
                verdict_log_id    {integer} PRIMARY KEY,
                checked_at        TEXT,
                price_1d    {real}, ret_1d    {real}, nifty_ret_1d    {real},
                price_5d    {real}, ret_5d    {real}, nifty_ret_5d    {real},
                price_20d   {real}, ret_20d   {real}, nifty_ret_20d   {real},
                price_60d   {real}, ret_60d   {real}, nifty_ret_60d   {real},
                price_250d  {real}, ret_250d  {real}, nifty_ret_250d  {real}
            )
        """)
        # Additive migration: sector peer-basket return per horizon (2026-09-30).
        if is_pg:
            for h in HORIZONS_DAYS:
                cur.execute(f"ALTER TABLE verdict_forward_returns "
                            f"ADD COLUMN IF NOT EXISTS sector_ret_{h}d {real}")
        else:
            cur.execute("PRAGMA table_info(verdict_forward_returns)")
            have = {row[1] for row in cur.fetchall()}
            for h in HORIZONS_DAYS:
                if f"sector_ret_{h}d" not in have:
                    try:
                        cur.execute(f"ALTER TABLE verdict_forward_returns "
                                    f"ADD COLUMN sector_ret_{h}d {real}")
                    except Exception as e:   # another connection added it first
                        if "duplicate column" not in str(e).lower():
                            raise
        # Additive migration: backfill_misses counts backfill passes that
        # found this row's price history dead (see _MAX_BACKFILL_MISSES).
        if is_pg:
            cur.execute("ALTER TABLE verdict_log "
                        "ADD COLUMN IF NOT EXISTS backfill_misses INTEGER DEFAULT 0")
        else:
            cur.execute("PRAGMA table_info(verdict_log)")
            if "backfill_misses" not in {row[1] for row in cur.fetchall()}:
                try:
                    cur.execute("ALTER TABLE verdict_log "
                                "ADD COLUMN backfill_misses INTEGER DEFAULT 0")
                except Exception as e:   # another connection added it first
                    if "duplicate column" not in str(e).lower():
                        raise
        # Additive migration (2026-10-08): SHADOW breadth regime read at log
        # time. Recorded only for a later re-test; never read by scoring.
        # Additive migration (2026-11-27): rows rebuilt after the fact by the
        # Tomorrow's Watchlist backfill (scripts/warm_tomorrow_watchlist.py
        # --as-of). backfilled=1 keeps them out of WATCHLIST_RULE.
        _shadow_cols = (("breadth_label", "TEXT"), ("breadth_pct_above_50dma", real),
                        ("backfilled", "INTEGER DEFAULT 0"), ("backfill_note", "TEXT"),
                        # 2026-12-02: composite parts + market regime at log time, so each
                        # component can be graded on its own. NULL when the writer lacks them.
                        ("technical_score", real), ("momentum_score", real),
                        ("volume_score", real), ("sentiment_score", real),
                        ("market_regime", "TEXT"),
                        # 2026-12-17 (HIGH_BAR_2026-12): lab trend stage + SHADOW "main + 52-week high"
                        # score (composite + lab high_tight part). Recorded for a March 2027 re-check only.
                        ("lab_stage", "INTEGER"), ("shadow_main_52w", real))
        if is_pg:
            for c, t in _shadow_cols:
                cur.execute(f"ALTER TABLE verdict_log ADD COLUMN IF NOT EXISTS {c} {t}")
        else:
            cur.execute("PRAGMA table_info(verdict_log)")
            have_v = {row[1] for row in cur.fetchall()}
            for c, t in _shadow_cols:
                if c not in have_v:
                    try:
                        cur.execute(f"ALTER TABLE verdict_log ADD COLUMN {c} {t}")
                    except Exception as e:   # another connection added it first
                        if "duplicate column" not in str(e).lower():
                            raise
        # Second benchmark (2026-12-02): equal-weight average return of the
        # scan universe from each logged_date's close, one row per date.
        ew_cols = ", ".join(f"ew_ret_{h}d {real}" for h in HORIZONS_DAYS)
        cur.execute(f"""
            CREATE TABLE IF NOT EXISTS universe_ew_returns (
                logged_date TEXT PRIMARY KEY, checked_at TEXT, {ew_cols}
            )
        """)
        conn.commit()
    _schema_ready_for = key


_BREADTH_SHADOW_TTL_S = 15 * 60
_breadth_shadow_cache: Dict[str, Any] = {"t": 0.0, "val": (None, None)}


def _breadth_shadow() -> Tuple[Optional[str], Optional[float]]:
    """(breadth_label, pct_above_50dma) from the persisted scan snapshot, else the on-disk
    bhavcopy cache, or (None, None).

    No downloads; the persisted snapshot is one KV read (a DB SELECT on Postgres),
    memoised for 15 minutes so at most one read per window; never raises. SHADOW
    data: logged next to the verdict, with no effect on it.
    """
    c = _breadth_shadow_cache
    if c["t"] and time.monotonic() - c["t"] < _BREADTH_SHADOW_TTL_S:
        return c["val"]
    val: Tuple[Optional[str], Optional[float]] = (None, None)
    try:
        from data.market_breadth_loader import latest_snapshot   # persisted KV, then disk
        snap = latest_snapshot(max_downloads=0)
        if snap and snap.get("breadth_label") not in (None, "unknown"):
            pct = snap.get("pct_above_50dma")
            val = (str(snap["breadth_label"]), round(float(pct), 2) if pct is not None else None)
    except Exception as e:
        _log.debug("breadth shadow unavailable: %s: %s", type(e).__name__, e)
    c.update(t=time.monotonic(), val=val)
    return val


_SUB_SCORE_KEYS = ("technical", "momentum", "volume", "sentiment")


def _num(d: Optional[Dict[str, Any]], k: str) -> Optional[float]:
    try:
        v = (d or {}).get(k)
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def _regime_at_log(as_of: Optional[_dt.date]) -> Optional[str]:
    """The score's own regime label (e.g. trend_up), read from its 30-min cache. A
    backfill gets one only when it runs inside a point-in-time window; never raises."""
    try:
        from analysis import score as _score
        if as_of is not None and _score._as_of() != as_of:
            return None
        lbl = _score._live_regime_label()
        return str(lbl) if lbl else None
    except Exception:
        return None


# ─────────────────────────────────────────────────────────────────────────────
# Write path — log_verdict()
# ─────────────────────────────────────────────────────────────────────────────

def log_verdict(*,
                ticker:          str,
                final_verdict:   Any,          # analysis.final_verdict.FinalVerdict
                entry_price:     Optional[float] = None,
                composite_score: Optional[float] = None,   # FV doesn't expose it
                thesis_score:    Optional[int]   = None,   # ditto
                signal_tags:     Optional[List[str]] = None,
                source:          str = "analyze_page",
                horizon:         Optional[str]  = None,
                as_of:           Optional[_dt.date] = None,
                backfill_note:   Optional[str]  = None,
                sub_scores:      Optional[Dict[str, Any]] = None,  # keys technical/momentum/volume/sentiment
                ) -> Optional[int]:
    """
    Persist ONE verdict row. Idempotent per (logged_date, ticker, horizon, source):
    calling twice on the same day for the same ticker is a no-op.

    as_of: a BACKFILLED row rebuilt after the fact for that past session
    (logged_date = as_of, logged_at = 15:50 IST that day, backfilled = 1,
    `backfill_note` says when and how; no breadth shadow, which is latest-only).
    The same unique key means a backfill never overwrites a row logged live.

    Every failure is caught and logged — the ledger is a background concern
    and must NEVER surface an exception in the user-facing page render.
    Returns the row id on insert, None on dedup or any failure.
    """
    try:
        ensure_schema()
        fv = final_verdict
        if fv is None:
            return None
        from analysis.final_verdict import VERDICTS as _VERDICTS
        if getattr(fv, "verdict", None) not in _VERDICTS:
            # e.g. the long lens's INSUFFICIENT_DATA — no directional read to grade
            return None
        now = _now_ist()
        labels = getattr(fv, "subsystem_labels", {}) or {}

        # Extract the raw subsystem numbers from labels where the FinalVerdict
        # exposes them (as strings like "73/90"); we store the raw number so
        # calibration groupers can bucket cleanly.
        def _num_before(sep: str, s: Any) -> Optional[float]:
            try:
                return float(str(s).split(sep, 1)[0])
            except Exception:
                return None

        tqs_num = _num_before("/", labels.get("tqs"))
        qual_num = _num_before("/", labels.get("quality"))

        # thesis_score lives on the FinalVerdict indirectly via the message —
        # we don't have it as a field, so we leave it None here. The banner
        # caller CAN pass it via subsystem_labels if desired; the ledger
        # doesn't require it for calibration to work.
        if as_of is not None:
            if not is_trading_day(as_of) or as_of > last_closed_session(now):
                _log.warning("log_verdict(%s): backfill date %s is not a closed session", ticker, as_of)
                return None
            logged_at = _dt.datetime.combine(as_of, _dt.time(15, 50)).isoformat(timespec="seconds")
            logged_date = as_of.isoformat()
            shadow: Tuple[Optional[str], Optional[float]] = (None, None)
        else:
            logged_at = now.replace(tzinfo=None).isoformat(timespec="seconds")   # IST, naive like old rows
            logged_date = session_date(now).isoformat()
            shadow = _breadth_shadow()     # SHADOW: recorded only, never read by scoring
        parts = tuple(_num(sub_scores, k) for k in _SUB_SCORE_KEYS)
        _stage, _ht, _sc = (v if v == v else None   # NaN (a pandas row) counts as missing
                            for v in (_num(sub_scores, k) for k in ("lab_stage", "high_tight", "score")))
        lab_shadow = (int(_stage) if _stage is not None else None,
                      round(_sc + _ht, 1) if _sc is not None and _ht is not None else None)
        regime = _regime_at_log(as_of)
        row = (
            logged_at,
            logged_date,
            ticker,
            float(entry_price) if entry_price is not None else None,
            str(getattr(fv, "verdict", "") or "") or None,
            int(getattr(fv, "conviction", 0) or 0),
            str(getattr(fv, "confidence", "") or "") or None,
            (horizon or getattr(fv, "horizon", "medium") or "medium"),
            float(composite_score) if composite_score is not None else None,
            labels.get("composite"),
            tqs_num,
            labels.get("valuation"),
            labels.get("thesis"),
            int(thesis_score) if thesis_score is not None else None,
            qual_num,
            labels.get("flags"),
            getattr(fv, "limiting_gate", None),
            (getattr(fv, "primary_reason", "") or "")[:500] or None,
            source,
            *shadow,
            1 if as_of is not None else 0,
            ((backfill_note or "")[:500] or None) if as_of is not None else None,
            *parts,
            regime,
            *lab_shadow,
        )
        cols = ("logged_at,logged_date,ticker,entry_price,verdict,conviction,"
                "confidence,horizon,composite_score,composite_action,tqs,"
                "valuation_posture,thesis_verdict,thesis_score,quality_score,"
                "quality_flags,limiting_gate,primary_reason,source,"
                "breadth_label,breadth_pct_above_50dma,backfilled,backfill_note,"
                "technical_score,momentum_score,volume_score,sentiment_score,market_regime,"
                "lab_stage,shadow_main_52w")
        placeholders = ",".join(["?"] * len(row))

        with _store._get_conn() as conn:
            cur = conn.cursor()
            try:
                if _store._is_pg():
                    cur.execute(_store._q(
                        f"INSERT INTO verdict_log ({cols}) VALUES ({placeholders}) "
                        f"ON CONFLICT (logged_date, ticker, horizon, source) DO NOTHING "
                        f"RETURNING id"), row)
                    got = cur.fetchone()
                    new_id = int(got[0]) if got else None
                else:
                    cur.execute(
                        f"INSERT OR IGNORE INTO verdict_log ({cols}) VALUES ({placeholders})",
                        row)
                    new_id = int(cur.lastrowid) if cur.lastrowid else None
                # Persist the signal tags associated with this verdict (if any).
                # PRIMARY KEY (verdict_log_id, tag) → duplicate tag inserts are
                # no-ops. Only fired when we actually got a new_id (dedup case
                # would insert against a stale id).
                if new_id and signal_tags:
                    for _tag in {str(t)[:64] for t in signal_tags if t}:
                        try:
                            cur.execute(_store._q(
                                "INSERT INTO verdict_signal_tags (verdict_log_id, tag) "
                                "VALUES (?, ?)"), (new_id, _tag))
                        except Exception:
                            pass    # duplicate — safe to ignore
                conn.commit()
                return new_id
            except Exception as e:
                # De-duplication collisions & schema drift both land here.
                # Never a page-level error — just log and move on.
                _log.debug("log_verdict(%s, source=%s) insert failed: %s",
                           ticker, source, e)
                return None
    except Exception as e:
        _log.debug("log_verdict(%s) outer failed: %s: %s",
                   ticker, type(e).__name__, e)
        return None


# ─────────────────────────────────────────────────────────────────────────────
# Read path
# ─────────────────────────────────────────────────────────────────────────────

class LedgerUnavailable(RuntimeError):
    """The ledger could not be read (DB pool / connection / query failure).

    Distinct from an empty ledger: callers that report counts must say "couldn't
    read" rather than "0 verdicts". `error_type` is the underlying exception's
    class name — safe to show in the UI (the message may carry DB details)."""

    def __init__(self, cause: BaseException):
        self.cause = cause
        self.error_type = type(cause).__name__
        super().__init__(f"{self.error_type}: {cause}")


# Exception class names (anywhere in the MRO) worth one retry: pool exhaustion
# (trade_store's semaphore-gated _get_conn raises psycopg2's PoolError after its
# wait), dropped / not-yet-open connections and locked SQLite files. Matched by
# name so this module needn't import psycopg2. Anything else (bad SQL, schema
# drift) fails fast — retrying would only double the wait.
_TRANSIENT_ERROR_NAMES = frozenset({"PoolError", "OperationalError", "InterfaceError",
                                    "TimeoutError", "ConnectionError"})
# Back-off before each retry, in seconds. One short retry: right after a reboot
# the first-run universe scan can hold every pool slot for a few seconds.
_LEDGER_RETRY_DELAYS_S: tuple = (2.0,)

# DataFrame.attrs key set on the empty frame returned when the ledger read
# failed, so "couldn't read" can be told apart from "nothing played out yet".
LEDGER_ERROR_ATTR = "ledger_error"


def _is_transient(e: BaseException) -> bool:
    return any(c.__name__ in _TRANSIENT_ERROR_NAMES for c in type(e).__mro__)


def _unavailable_frame(err: "LedgerUnavailable") -> pd.DataFrame:
    df = pd.DataFrame()
    df.attrs[LEDGER_ERROR_ATTR] = err.error_type
    return df


def ledger_error(df: Optional[pd.DataFrame]) -> Optional[str]:
    """Error type name if `df` came back empty because the ledger read failed,
    else None (a genuinely empty or populated result)."""
    if df is None:
        return None
    return df.attrs.get(LEDGER_ERROR_ATTR)


def load_ledger(*, ticker: Optional[str] = None,
                source: Optional[str] = None,
                limit: int = 500,
                on_error: str = "empty") -> pd.DataFrame:
    """
    Load the ledger, joined with any forward returns already computed.

    A transient pool / connection error is retried once after a short back-off.
    If the read still fails: on_error="empty" (default) logs it and returns an
    empty DataFrame tagged so `ledger_error(df)` names the failure — never
    raises; on_error="raise" raises LedgerUnavailable so the caller can say
    "couldn't read" instead of reporting zero verdicts.
    """
    if on_error not in ("empty", "raise"):
        raise ValueError(f"on_error must be 'empty' or 'raise', not {on_error!r}")
    delays = list(_LEDGER_RETRY_DELAYS_S)
    while True:
        try:
            return _read_ledger(ticker=ticker, source=source, limit=limit)
        except Exception as e:
            if delays and _is_transient(e):
                delay = delays.pop(0)
                _log.info("load_ledger: %s, retrying in %.1fs", type(e).__name__, delay)
                time.sleep(delay)
                continue
            _log.warning("load_ledger failed: %s: %s", type(e).__name__, e)
            err = LedgerUnavailable(e)
            if on_error == "raise":
                raise err from e
            return _unavailable_frame(err)


def _read_ledger(*, ticker: Optional[str], source: Optional[str], limit: int) -> pd.DataFrame:
    ensure_schema()
    where, params = [], []
    if ticker:
        where.append("v.ticker = ?")
        params.append(ticker)
    if source:
        where.append("v.source = ?")
        params.append(source)
    wsql = ("WHERE " + " AND ".join(where)) if where else ""
    sql = _store._q(f"""
        SELECT v.*,
               r.checked_at,
               r.price_1d,   r.ret_1d,   r.nifty_ret_1d,
               r.price_5d,   r.ret_5d,   r.nifty_ret_5d,
               r.price_20d,  r.ret_20d,  r.nifty_ret_20d,
               r.price_60d,  r.ret_60d,  r.nifty_ret_60d,
               r.price_250d, r.ret_250d, r.nifty_ret_250d,
               r.sector_ret_1d, r.sector_ret_5d, r.sector_ret_20d,
               r.sector_ret_60d, r.sector_ret_250d,
               u.ew_ret_1d, u.ew_ret_5d, u.ew_ret_20d, u.ew_ret_60d, u.ew_ret_250d
        FROM verdict_log v
        LEFT JOIN verdict_forward_returns r ON r.verdict_log_id = v.id
        LEFT JOIN universe_ew_returns u ON u.logged_date = v.logged_date
        {wsql}
        ORDER BY v.logged_at DESC
        LIMIT ?
    """)
    params.append(int(limit))
    with _store._get_conn() as conn:
        return _fix_known_splits(read_sql_df(sql, conn, params=tuple(params)))


# Share splits / bonuses that a stored return straddled with the buying price still in old shares, so
# the drop in price per share was counted as a loss. (ticker, ex-date, new shares per old share).
# SBCL: 2:1 bonus, record date 24 Dec 2026 (company notice of 18 Dec).
KNOWN_SPLITS = (("SBCL.NS", _dt.date(2026, 12, 24), 3.0),)


def _fix_known_splits(df: pd.DataFrame) -> pd.DataFrame:
    """Correct those returns as they are read. The stored rows are left as they are."""
    for ticker, ex, factor in KNOWN_SPLITS:
        if df.empty or "ticker" not in df.columns:
            break
        for i in df.index[(df["ticker"] == ticker) & (df["logged_date"].astype(str) < ex.isoformat())]:
            logged = _dt.date.fromisoformat(str(df.at[i, "logged_date"])[:10])
            entry = pd.to_numeric(df.at[i, "entry_price"], errors="coerce")
            for h in HORIZONS_DAYS:
                price = pd.to_numeric(df.at[i, f"price_{h}d"], errors="coerce")
                ret = pd.to_numeric(df.at[i, f"ret_{h}d"], errors="coerce")
                if pd.isna(price) or pd.isna(ret) or not entry > 0 or horizon_target_date(logged, h) < ex:
                    continue
                start = price / (1 + ret / 100)       # the buying close the return was measured from
                if start > entry / factor ** 0.5:     # still in old shares (a new-share close is ~1/factor)
                    df.at[i, f"ret_{h}d"] = round((price * factor / start - 1) * 100, 4)
    return df


def ledger_stamp() -> str:
    """Cheap fingerprint of the ledger: row count, newest row id and newest
    forward-return check. A cache keyed on it (dashboard/shared/cache.py)
    refreshes as soon as a row is logged or a return is backfilled, without
    moving the whole table (audit 2026-11-25 F4). Raises on a failed read."""
    ensure_schema()
    sql = _store._q("""
        SELECT (SELECT COUNT(*) FROM verdict_log),
               (SELECT MAX(id) FROM verdict_log),
               (SELECT COUNT(*) FROM verdict_forward_returns),
               (SELECT MAX(checked_at) FROM verdict_forward_returns)
    """)
    with _store._get_conn() as conn:
        row = read_sql_df(sql, conn, params=()).iloc[0].tolist()
    return "|".join(str(x) for x in row)


def live_rows_on(logged_date: _dt.date, source: str) -> int:
    """How many rows logged LIVE (not backfilled) `source` holds for `logged_date`.
    A backfill skips a day that has any, so a rebuilt list never mixes into a
    live one. Raises on a failed read (the caller must not guess "none")."""
    ensure_schema()
    sql = _store._q("SELECT COUNT(*) FROM verdict_log WHERE logged_date = ? AND source = ? "
                    "AND COALESCE(backfilled, 0) = 0")
    with _store._get_conn() as conn:
        return int(read_sql_df(sql, conn, params=(logged_date.isoformat(), source)).iloc[0, 0])


TW_BUCKET_PREFIX = "tw:"


def tw_buckets(log_ids: List[int]) -> Dict[int, str]:
    """{verdict_log_id: bucket} for Tomorrow's Watchlist picks, read from their
    'tw:<bucket>' signal tag. Picks logged before buckets were tagged are
    simply absent. Never raises."""
    ids = [int(i) for i in log_ids if i is not None]
    if not ids:
        return {}
    try:
        ensure_schema()
        out: Dict[int, str] = {}
        with _store._get_conn() as conn:
            for i in range(0, len(ids), 500):
                chunk = ids[i:i + 500]
                sql = _store._q(
                    "SELECT verdict_log_id, tag FROM verdict_signal_tags "
                    f"WHERE tag LIKE ? AND verdict_log_id IN ({','.join(['?'] * len(chunk))})")
                df = read_sql_df(sql, conn, params=(TW_BUCKET_PREFIX + "%", *chunk))
                for lid, tag in zip(df.get("verdict_log_id", []), df.get("tag", [])):
                    out[int(lid)] = str(tag)[len(TW_BUCKET_PREFIX):]
        return out
    except Exception as e:
        _log.warning("tw_buckets failed: %s: %s", type(e).__name__, e)
        return {}


# ─────────────────────────────────────────────────────────────────────────────
# Backfill forward returns — nightly (tools/backfill_ledger.py) + Calibration page
# ─────────────────────────────────────────────────────────────────────────────

def _find_bar_dated(df: Optional[pd.DataFrame], target: _dt.date) -> Optional[tuple]:
    """(bar date, Close) of the first bar on-or-after `target`, or None."""
    if df is None or df.empty:
        return None
    # fetcher returns DatetimeIndex; normalize to date for the search
    try:
        idx_dates = pd.Series(df.index.date, index=df.index)
    except Exception:
        return None
    mask = idx_dates >= target
    if not mask.any():
        return None
    try:
        return idx_dates[mask].iloc[0], float(df.loc[mask].iloc[0]["Close"])
    except (KeyError, ValueError, TypeError):
        return None


def _find_bar(df: pd.DataFrame, target: _dt.date) -> Optional[float]:
    """Return the first Close on-or-after `target` (skips weekends/holidays)."""
    got = _find_bar_dated(df, target)
    return None if got is None else got[1]


def _session_close(df: Optional[pd.DataFrame], session: _dt.date) -> Optional[float]:
    """Close of `session` (first bar on-or-after it), but only when the history
    actually starts on or before that session — otherwise the "first bar
    on-or-after" would silently be some later day's close."""
    if df is None or df.empty:
        return None
    try:
        if pd.Timestamp(df.index[0]).date() > session:
            return None
    except Exception:
        return None
    return _find_bar(df, session)


def _fetch_history(ticker: str) -> Optional[pd.DataFrame]:
    """One-year history through today. Errors → None (silent skip)."""
    try:
        from data.fetcher import fetch_single
        # 2y: a 250-trading-day horizon needs more than a calendar year back.
        df = fetch_single(ticker, period="2y", interval="1d")
        if df is None or df.empty:
            return None
        # Normalize index to DatetimeIndex ordered ascending
        df = df.sort_index()
        return df
    except Exception as e:
        _log.debug("_fetch_history(%s) failed: %s", ticker, e)
        return None


# Upper bound on candidate rows pulled per backfill call (ids + dates only).
_BACKFILL_CANDIDATE_CAP = 20000

# A row stops being retried after this many backfill passes found its price
# history dead (delisted / renamed ticker): no history at all, no bar on or
# after the logged date, or a last bar _STALE_BEHIND_NIFTY_SESSIONS+ sessions
# older than NIFTY's. Misses are only counted while the NIFTY fetch works, so
# a network outage never burns retries; the session gap absorbs the EOD lag
# and a slower provider tier serving the ticker a session behind NIFTY (a
# delisted name falls weeks behind). Any successful fill resets the count.
_MAX_BACKFILL_MISSES = 5
_STALE_BEHIND_NIFTY_SESSIONS = 3


def _reached_cutoff(today: _dt.date, h: int) -> _dt.date:
    """Exclusive upper bound on logged_date for horizon h to be reached by
    `today`: the session after (today - h sessions). A weekend/holiday date
    shares the previous session's targets, so it is reached on the same day."""
    s = today
    for _ in range(h):
        s = _prev_session(s)
    return horizon_target_date(s, 1)


def backfill_returns(*, max_rows: int = 200,
                     attempted: Optional[Set[int]] = None) -> Dict[str, int]:
    """
    Fill missing forward-return columns for eligible log rows.

    A row is eligible for horizon H if:
      (today - logged_date) >= H days AND that horizon's ret column is NULL.

    We process at most max_rows log rows per call to keep the page render
    snappy. Rows not touched this call are picked up on the next Calibration
    page visit.

    attempted: for multi-pass callers (tools/backfill_ledger.py). Rows whose
    id is in the set are skipped, and every row scanned is added to it — so a
    row that can't fill yet (EOD lag, dead ticker) is tried once per run
    instead of holding a batch slot on every pass and burning its whole
    _MAX_BACKFILL_MISSES budget in one run.

    Returns {"scanned": n, "updated": n, "tickers_fetched": n,
    "skipped_no_entry_bar": n}.
    """
    stats = {"scanned": 0, "updated": 0, "tickers_fetched": 0, "skipped_no_entry_bar": 0,
             "nifty_missing": 0}
    try:
        ensure_schema()
        today = last_closed_session()

        # Load rows needing work: any horizon column still None, logged before
        # the last closed session (a row from that session can't have reached
        # even the 1-session horizon).
        #
        # FIX LEDGER-STARVE (2026-09-28): this used to take the max_rows
        # NEWEST rows needing work. Scan pages log 30-60 rows a day, so the
        # newest 200 were always too recent for any horizon — every page load
        # updated 0 rows while ~430 eligible older rows never got 1d/5d
        # returns. max_rows now applies only AFTER keeping rows with at least
        # one missing horizon that has actually been reached.
        #
        # The reached test is pre-applied in SQL too (per-horizon logged_date
        # cutoffs): every row under a year old has price_250d NULL, so without
        # it the _BACKFILL_CANDIDATE_CAP newest rows would be mostly unreached
        # gaps and, past that many rows, the oldest rows — the ones whose
        # 60d/250d targets come due — would never be selected.
        # A filled stock return with no NIFTY leg is a gap too (audit 2026-12-06
        # #1): only the missing NIFTY column is filled for it.
        gaps = " OR ".join(f"((r.price_{h}d IS NULL OR r.nifty_ret_{h}d IS NULL) "
                           f"AND v.logged_date < ?)" for h in HORIZONS_DAYS)
        sql = _store._q(f"""
            SELECT v.id, v.ticker, v.logged_date, v.entry_price, v.backfill_misses,
                   r.price_1d, r.price_5d, r.price_20d, r.price_60d, r.price_250d,
                   r.nifty_ret_1d, r.nifty_ret_5d, r.nifty_ret_20d, r.nifty_ret_60d,
                   r.nifty_ret_250d
            FROM verdict_log v
            LEFT JOIN verdict_forward_returns r ON r.verdict_log_id = v.id
            WHERE v.logged_date < ?
              AND COALESCE(v.backfill_misses, 0) < ?
              AND ({gaps})
            ORDER BY v.logged_at DESC
            LIMIT ?
        """)
        cutoffs = [_reached_cutoff(today, h).isoformat() for h in HORIZONS_DAYS]
        with _store._get_conn() as conn:
            rows = read_sql_df(sql, conn, params=(today.isoformat(), _MAX_BACKFILL_MISSES,
                                                  *cutoffs, _BACKFILL_CANDIDATE_CAP))
        if attempted:
            rows = rows[~rows["id"].astype(int).isin(attempted)]
        if rows.empty:
            return stats

        def _has_reached_gap(r) -> bool:
            try:
                logged = _dt.date.fromisoformat(str(r["logged_date"]))
            except ValueError:
                return False
            return any(
                (pd.isna(r.get(f"price_{h}d")) or pd.isna(r.get(f"nifty_ret_{h}d")))
                and horizon_target_date(logged, h) <= today
                for h in HORIZONS_DAYS
            )

        rows = rows[rows.apply(_has_reached_gap, axis=1)].head(max_rows)
        if rows.empty:
            return stats
        stats["scanned"] = len(rows)
        if attempted is not None:
            attempted.update(int(i) for i in rows["id"])

        # Fetch history once per unique ticker (Nifty benchmark always fetched).
        tickers = sorted(set(rows["ticker"].tolist()) | {NIFTY_BENCH})
        hist: Dict[str, Optional[pd.DataFrame]] = {}
        for t in tickers:
            hist[t] = _fetch_history(t)
            if hist[t] is not None:
                stats["tickers_fetched"] += 1
        nifty_df = hist.get(NIFTY_BENCH)
        # Only judge a ticker dead while the data source is demonstrably up.
        nifty_last = _last_bar_date(nifty_df)
        misses: List[int] = []
        resets: List[int] = []
        pending: List[tuple] = []   # (log_id, updates), written in one transaction below

        # Compute + upsert one row at a time.
        for _, r in rows.iterrows():
            try:
                log_id = int(r["id"])
                ticker = str(r["ticker"])
                logged = _dt.date.fromisoformat(str(r["logged_date"]))

                tdf = hist.get(ticker)
                if tdf is None:
                    if nifty_last is not None:
                        misses.append(log_id)
                    continue

                # "First bar on-or-after" a Saturday is Monday's close, which
                # made NIFTY's 1d return 0 against a stock return measured
                # from Friday — see _entry_session.
                anchor = _entry_session(logged)

                # FIX LEDGER-BASIS (review of #304): both legs are measured
                # close-to-close from the entry session. The logged
                # entry_price is whatever the scan saw (often intraday since
                # #304), while NIFTY was always anchored on the session
                # close — mixing the two made "edge vs Nifty" partly an
                # intraday-vs-close artefact. entry_price stays in
                # verdict_log for display only. When the history no longer
                # reaches the entry session the row is skipped (no return is
                # written): falling back to the logged price would put the
                # stock leg on a different basis from NIFTY's.
                entry = _session_close(tdf, anchor)
                if entry is None or pd.isna(entry) or entry <= 0:
                    stats["skipped_no_entry_bar"] += 1
                    if _ticker_dead(tdf, nifty_last):
                        misses.append(log_id)
                    continue

                nifty_entry = _session_close(nifty_df, anchor)

                updates: Dict[str, Optional[float]] = {}
                for h in HORIZONS_DAYS:
                    target = horizon_target_date(logged, h)
                    if target > today:
                        continue     # horizon not yet reached
                    # Skip horizons already filled; fill only what is missing.
                    have_price = pd.notna(r.get(f"price_{h}d"))
                    if have_price and pd.notna(r.get(f"nifty_ret_{h}d")):
                        continue
                    bar = _find_bar_dated(tdf, target)
                    if bar is None:
                        continue
                    bar_day, price = bar
                    # Audit 2026-12-06 #4: a bar after the last closed session is
                    # today's live bar, not a settled close; one more than 2
                    # sessions after the target is a different window. Leave pending.
                    if bar_day > today or bar_day > horizon_target_date(target, 2):
                        continue
                    # NIFTY is priced on the stock's own bar date, so both legs
                    # cover the same window.
                    n_bar = _find_bar_dated(nifty_df, bar_day)
                    if not nifty_entry or nifty_entry <= 0 or n_bar is None or n_bar[0] != bar_day:
                        # Audit #1: never a stock return without its NIFTY leg.
                        stats["nifty_missing"] += 1
                        continue
                    updates[f"nifty_ret_{h}d"] = round((n_bar[1] / nifty_entry - 1.0) * 100.0, 4)
                    if not have_price:
                        updates[f"price_{h}d"] = round(float(price), 4)
                        updates[f"ret_{h}d"] = round((price / entry - 1.0) * 100.0, 4)

                if not updates:
                    # A reached horizon with no bar: dead only if this ticker's
                    # history stops before NIFTY's (not just the EOD lag).
                    if _ticker_dead(tdf, nifty_last):
                        misses.append(log_id)
                    continue
                pending.append((log_id, updates))
                if pd.notna(r.get("backfill_misses")) and int(r["backfill_misses"]) > 0:
                    resets.append(log_id)
            except Exception as e:
                _log.debug("backfill row failed id=%s: %s", r.get("id"), e)
                continue
        _upsert_returns(pending)
        stats["updated"] = len(pending)
        _record_misses(misses)
        _record_misses(resets, reset=True)
    except Exception as e:
        _log.warning("backfill_returns failed: %s: %s", type(e).__name__, e)
    return stats


def is_retired(df: pd.DataFrame) -> pd.Series:
    """Rows the backfill gave up on (stock stopped trading: delisted /
    suspended, _MAX_BACKFILL_MISSES dead passes). A filled return on such a
    row was settled at the stock's last known close (settle_retired_rows)."""
    if df is None or "backfill_misses" not in getattr(df, "columns", ()):
        return pd.Series(False, index=getattr(df, "index", None), dtype=bool)
    return pd.to_numeric(df["backfill_misses"], errors="coerce").fillna(0) >= _MAX_BACKFILL_MISSES


def settle_retired_rows(*, max_rows: int = _BACKFILL_CANDIDATE_CAP) -> Dict[str, int]:
    """Owner decision 2026-12-06 (audit #3): a retired row (is_retired) whose
    reached horizons are still empty is settled at the stock's LAST known close
    — the stock is held flat from its last bar to the target — against NIFTY's
    close on the target date. Fills only missing columns and never deletes;
    the row's backfill_misses is what marks it settled-at-last-price. Rows
    whose history is gone entirely, or no longer reaches the entry session,
    stay unsettled. Never raises."""
    stats = {"candidates": 0, "settled": 0}
    try:
        ensure_schema()
        today = last_closed_session()
        cols = ", ".join(f"r.price_{h}d, r.nifty_ret_{h}d" for h in HORIZONS_DAYS)
        gaps = " OR ".join(f"r.price_{h}d IS NULL" for h in HORIZONS_DAYS)
        sql = _store._q(f"""
            SELECT v.id, v.ticker, v.logged_date, {cols}
            FROM verdict_log v
            LEFT JOIN verdict_forward_returns r ON r.verdict_log_id = v.id
            WHERE COALESCE(v.backfill_misses, 0) >= ? AND v.logged_date < ? AND ({gaps})
            ORDER BY v.logged_at DESC
            LIMIT ?
        """)
        with _store._get_conn() as conn:
            rows = read_sql_df(sql, conn, params=(_MAX_BACKFILL_MISSES, today.isoformat(), int(max_rows)))
        if rows.empty:
            return stats
        stats["candidates"] = len(rows)
        nifty_df = _fetch_history(NIFTY_BENCH)
        if nifty_df is None:
            return stats
        hist = {t: _fetch_history(t) for t in sorted(set(rows["ticker"]))}
        pending: List[tuple] = []
        for _, r in rows.iterrows():
            tdf = hist.get(str(r["ticker"]))
            try:
                logged = _dt.date.fromisoformat(str(r["logged_date"])[:10])
            except ValueError:
                continue
            anchor = _entry_session(logged)
            entry = _session_close(tdf, anchor)
            n_entry = _session_close(nifty_df, anchor)
            last_day = _last_bar_date(tdf)
            if not entry or entry <= 0 or not n_entry or last_day is None:
                continue
            last_close = float(tdf["Close"].iloc[-1])
            updates: Dict[str, Optional[float]] = {}
            for h in HORIZONS_DAYS:
                target = horizon_target_date(logged, h)
                # Traded through the target: the normal backfill's job, not this one.
                if target > today or pd.notna(r.get(f"price_{h}d")) or last_day >= target:
                    continue
                n_bar = _find_bar_dated(nifty_df, target)
                if n_bar is None or n_bar[0] != target:
                    continue
                updates[f"price_{h}d"] = round(last_close, 4)
                updates[f"ret_{h}d"] = round((last_close / entry - 1.0) * 100.0, 4)
                if pd.isna(r.get(f"nifty_ret_{h}d")):
                    updates[f"nifty_ret_{h}d"] = round((n_bar[1] / n_entry - 1.0) * 100.0, 4)
            if updates:
                pending.append((int(r["id"]), updates))
        _upsert_returns(pending)
        stats["settled"] = len(pending)
    except Exception as e:
        _log.warning("settle_retired_rows failed: %s: %s", type(e).__name__, e)
    return stats


def _ticker_dead(tdf: Optional[pd.DataFrame], nifty_last: Optional[_dt.date]) -> bool:
    """A ticker's history stops well before NIFTY's (not just the EOD lag)."""
    t_last = _last_bar_date(tdf)
    return (nifty_last is not None and t_last is not None
            and horizon_target_date(t_last, _STALE_BEHIND_NIFTY_SESSIONS) <= nifty_last)


def _last_bar_date(df: Optional[pd.DataFrame]) -> Optional[_dt.date]:
    """Date of the last bar in a fetched history, or None."""
    if df is None or df.empty:
        return None
    try:
        return pd.Timestamp(df.index[-1]).date()
    except Exception:
        return None


def _entry_session(logged: _dt.date) -> _dt.date:
    """The session whose close a row's entry price is. Rows logged before
    session dating (d5d7a3b) can carry a weekend or holiday logged_date; their
    prices are the previous session's close. Horizon targets are unaffected:
    horizon_target_date(Sat, h) == horizon_target_date(Fri, h)."""
    return logged if is_trading_day(logged) else _prev_session(logged)


def backfill_sector_returns(*, max_rows: int = _BACKFILL_CANDIDATE_CAP) -> Dict[str, int]:
    """Fill sector_ret_{h}d — the verdict's own sector peer-basket return over
    the same window — for every horizon whose stock return is already filled.

    No network: baskets are built from NSE bhavcopy closes already stored in
    nse_delivery_daily (see analysis.sector_baskets). Windows the stored closes
    don't fully cover stay NULL and are retried on the next call (cheap).
    Tickers outside data/universe.SECTOR_MAP have no basket and are skipped.
    """
    stats = {"candidates": 0, "updated": 0}
    try:
        from analysis.sector_baskets import basket_daily_returns, basket_return
        from data.universe import SECTOR_MAP

        ensure_schema()
        with _store._get_conn() as conn:
            cur = conn.cursor()
            cur.execute("SELECT MAX(date) FROM nse_delivery_daily")
            got = cur.fetchone()
        if not got or not got[0]:
            return stats
        last_close = _dt.date.fromisoformat(str(got[0]))
        mapped = sorted(t for t, s in SECTOR_MAP.items() if s and s != "Other")
        gaps = " OR ".join(f"(r.ret_{h}d IS NOT NULL AND r.sector_ret_{h}d IS NULL)"
                           for h in HORIZONS_DAYS)
        cols = ", ".join(f"r.ret_{h}d, r.sector_ret_{h}d" for h in HORIZONS_DAYS)
        sql = _store._q(f"""
            SELECT v.id, v.ticker, v.logged_date, {cols}
            FROM verdict_log v
            JOIN verdict_forward_returns r ON r.verdict_log_id = v.id
            WHERE ({gaps}) AND v.ticker IN ({",".join(["?"] * len(mapped))})
            ORDER BY v.logged_at DESC
            LIMIT ?
        """)
        with _store._get_conn() as conn:
            rows = read_sql_df(sql, conn, params=(*mapped, int(max_rows)))
        if rows.empty:
            return stats
        rows["sector"] = rows["ticker"].map(SECTOR_MAP)
        logged = pd.to_datetime(rows["logged_date"]).dt.date

        # Only windows the stored closes can already cover: target <= last close.
        def _fillable(r, d) -> List[int]:
            return [h for h in HORIZONS_DAYS
                    if pd.notna(r[f"ret_{h}d"]) and pd.isna(r[f"sector_ret_{h}d"])
                    and horizon_target_date(d, h) <= last_close]
        # Windows start at the entry session: a weekend/holiday logged_date
        # has no stored close, so basket_return() returned None for every
        # such row (all 176 open candidates on 2026-10-05).
        todo = [(r, _entry_session(d), _fillable(r, d))
                for (_, r), d in zip(rows.iterrows(), logged)]
        todo = [t for t in todo if t[2]]
        stats["candidates"] = len(todo)
        if not todo:
            return stats                    # nothing coverable yet — skip the close read
        lo = min(d for _, d, _ in todo)
        hi = min(last_close, max(horizon_target_date(d, max(hs)) for _, d, hs in todo))

        sector_of = {t.replace(".NS", ""): sec for t, sec in SECTOR_MAP.items()}
        syms = sorted(sector_of)
        ph = ",".join(["?"] * len(syms))
        with _store._get_conn() as conn:
            closes = read_sql_df(_store._q(
                f"SELECT symbol, date, close FROM nse_delivery_daily "
                f"WHERE date >= ? AND date <= ? AND symbol IN ({ph})"),
                conn, params=(lo.isoformat(), hi.isoformat(), *syms))
        daily = basket_daily_returns(closes, sector_of)
        if daily.empty:
            return stats

        for r, d, hs in todo:
            updates: Dict[str, float] = {}
            for h in hs:
                v = basket_return(daily, r["sector"], d, horizon_target_date(d, h))
                if v is not None:
                    updates[f"sector_ret_{h}d"] = round(v, 4)
            if updates:
                _set_forward_columns(int(r["id"]), updates)
                stats["updated"] += 1
    except Exception as e:
        _log.warning("backfill_sector_returns failed: %s: %s", type(e).__name__, e)
    return stats


UNIVERSE_LEVEL = "niftytotalmarket"   # the scan universe (dashboard/shared/cache.py)


def backfill_universe_returns() -> Dict[str, int]:
    """Fill universe_ew_returns: for each distinct logged_date in the ledger,
    the equal-weight average return of the scan universe over each horizon,
    from the entry session's close (analysis.sector_baskets.equal_weight_return).
    Stored once per date, so it is never recomputed per row. No network: NSE
    bhavcopy closes already in nse_delivery_daily. Windows the stored closes
    don't cover yet stay NULL and are retried next call. Never raises."""
    stats = {"candidates": 0, "updated": 0}
    try:
        from analysis.sector_baskets import equal_weight_return
        from data.universe import get_universe

        ensure_schema()
        with _store._get_conn() as conn:
            cur = conn.cursor()
            cur.execute("SELECT MAX(date) FROM nse_delivery_daily")
            got = cur.fetchone()
        if not got or not got[0]:
            return stats
        last_close = _dt.date.fromisoformat(str(got[0])[:10])
        cols = ", ".join(f"u.ew_ret_{h}d" for h in HORIZONS_DAYS)
        with _store._get_conn() as conn:
            rows = read_sql_df(_store._q(
                f"SELECT d.logged_date, {cols} FROM "
                f"(SELECT DISTINCT logged_date FROM verdict_log) d "
                f"LEFT JOIN universe_ew_returns u ON u.logged_date = d.logged_date"), conn)
        todo = []
        for _, r in rows.iterrows():
            try:
                logged = _dt.date.fromisoformat(str(r["logged_date"])[:10])
            except ValueError:
                continue
            hs = [h for h in HORIZONS_DAYS
                  if pd.isna(r[f"ew_ret_{h}d"]) and horizon_target_date(logged, h) <= last_close]
            if hs:
                todo.append((str(r["logged_date"]), logged, r, hs))
        stats["candidates"] = len(todo)
        if not todo:
            return stats
        lo = min(_entry_session(d) for _, d, _, _ in todo)
        hi = min(last_close, max(horizon_target_date(d, max(hs)) for _, d, _, hs in todo))
        syms = sorted({t.replace(".NS", "") for t in get_universe(UNIVERSE_LEVEL)})
        ph = ",".join(["?"] * len(syms))
        with _store._get_conn() as conn:
            closes = read_sql_df(_store._q(
                f"SELECT symbol, date, close FROM nse_delivery_daily "
                f"WHERE date >= ? AND date <= ? AND symbol IN ({ph})"),
                conn, params=(lo.isoformat(), hi.isoformat(), *syms))
        now = _dt.datetime.now().isoformat(timespec="seconds")
        with _store._get_conn() as conn:
            cur = conn.cursor()
            for key, d, r, hs in todo:
                vals = {f"ew_ret_{h}d": (None if pd.isna(r[f"ew_ret_{h}d"]) else float(r[f"ew_ret_{h}d"]))
                        for h in HORIZONS_DAYS}
                new = 0
                for h in hs:
                    v = equal_weight_return(closes, _entry_session(d), horizon_target_date(d, h))
                    if v is not None:
                        vals[f"ew_ret_{h}d"] = round(v, 4)
                        new += 1
                if not new:
                    continue
                cur.execute(_store._q("DELETE FROM universe_ew_returns WHERE logged_date = ?"), (key,))
                names = ["logged_date", "checked_at", *vals]
                cur.execute(_store._q(
                    f"INSERT INTO universe_ew_returns ({','.join(names)}) "
                    f"VALUES ({','.join(['?'] * len(names))})"), (key, now, *vals.values()))
                stats["updated"] += 1
            conn.commit()
    except Exception as e:
        _log.warning("backfill_universe_returns failed: %s: %s", type(e).__name__, e)
    return stats


def _set_forward_columns(log_id: int, updates: Dict[str, float]) -> None:
    set_clause = ", ".join(f"{k}=?" for k in updates)
    with _store._get_conn() as conn:
        cur = conn.cursor()
        cur.execute(_store._q(
            f"UPDATE verdict_forward_returns SET {set_clause} WHERE verdict_log_id=?"),
            (*updates.values(), log_id))
        conn.commit()


def _record_misses(log_ids: List[int], reset: bool = False) -> None:
    """Bump backfill_misses for rows whose history looked dead this pass, or
    (reset=True) zero it for rows that just filled a horizon."""
    if not log_ids:
        return
    placeholders = ",".join(["?"] * len(log_ids))
    new_val = "0" if reset else "COALESCE(backfill_misses, 0) + 1"
    try:
        with _store._get_conn() as conn:
            cur = conn.cursor()
            cur.execute(_store._q(
                f"UPDATE verdict_log SET backfill_misses = {new_val} "
                f"WHERE id IN ({placeholders})"), tuple(log_ids))
            conn.commit()
    except Exception as e:
        _log.debug("_record_misses failed for %d rows: %s", len(log_ids), e)


def _upsert_returns(items: List[tuple]) -> None:
    """Insert-or-update verdict_forward_returns for (log_id, updates) pairs on
    one connection with one commit. A connection + lookup + commit per row cost
    ~4 Postgres round trips a row and pushed a 690-row catch-up past the
    workflow's 15-minute step timeout (run 46741861971)."""
    if not items:
        return
    with _store._get_conn() as conn:
        cur = conn.cursor()
        ids = [i for i, _ in items]
        cur.execute(_store._q(
            "SELECT verdict_log_id FROM verdict_forward_returns "
            f"WHERE verdict_log_id IN ({','.join(['?'] * len(ids))})"), tuple(ids))
        existing = {int(row[0]) for row in cur.fetchall()}
        now = _dt.datetime.now().isoformat(timespec="seconds")
        for log_id, updates in items:
            _write_returns_row(cur, log_id, updates, now, log_id in existing)
        conn.commit()


def _write_returns_row(cur, log_id: int, updates: Dict[str, Optional[float]],
                       now: str, exists: bool) -> None:
    if not exists:
        cols = ["verdict_log_id", "checked_at"] + list(updates.keys())
        vals = [log_id, now] + list(updates.values())
        placeholders = ",".join(["?"] * len(cols))
        cur.execute(_store._q(
            f"INSERT INTO verdict_forward_returns ({','.join(cols)}) "
            f"VALUES ({placeholders})"), tuple(vals))
    else:
        set_clause = ", ".join([f"{k}=?" for k in updates.keys()] + ["checked_at=?"])
        vals = list(updates.values()) + [now, log_id]
        cur.execute(_store._q(
            f"UPDATE verdict_forward_returns SET {set_clause} "
            f"WHERE verdict_log_id=?"), tuple(vals))


# ─────────────────────────────────────────────────────────────────────────────
# Calibration aggregates
# ─────────────────────────────────────────────────────────────────────────────

def _wilson_lower(wins: int, n: int, z: float = 1.96) -> float:
    """Wilson lower-bound on a binomial proportion. Returns 0.0 for n=0."""
    if n <= 0:
        return 0.0
    p = wins / n
    denom = 1 + z*z / n
    centre = p + z*z / (2*n)
    margin = z * ((p*(1 - p)/n + z*z/(4*n*n)) ** 0.5)
    return max(0.0, (centre - margin) / denom)


# ─────────────────────────────────────────────────────────────────────────────
# Non-overlapping blocks (audit 2026-10-03 #26)
# ─────────────────────────────────────────────────────────────────────────────
# Day clustering (FIX CAL-DAYS) treats each session as one observation, but a
# 20-day return logged on Monday and another logged on Tuesday share 19 of
# their 20 days: they are not independent either. Grouping log dates into
# consecutive blocks of `horizon` NSE sessions gives windows that barely
# overlap, so a Wilson bound or t-stat over blocks is honest about how much
# evidence there really is.

_SESSION_EPOCH = np.datetime64("2020-01-01")
_VERDICT_DIRECTION = {"STRONG BUY": 1, "BUY": 1, "WATCH": 1, "AVOID": -1}


def _direction_of(df: pd.DataFrame) -> pd.Series:
    """+1 / -1 per row from its verdict, by the same _VERDICT_DIRECTION map the
    live scorecard uses, so every calibration number agrees on what a win is
    (audit 2026-11-25 F3). HOLD and unknown verdicts are NaN (no win/loss).
    A frame with no verdict column is treated as bullish-only (+1)."""
    if "verdict" not in df.columns:
        return pd.Series(1.0, index=df.index)
    v = df["verdict"].astype(str).str.strip().str.upper()
    return pd.to_numeric(v.map(_VERDICT_DIRECTION), errors="coerce")


# Owner decision 2026-12-02: Momentum Leaders logging is paused. Its rows stay
# in the ledger (never deleted) but are kept out of the pooled "Is the model
# working?" test (owner, 2026-12-06).
PAUSED_SOURCES: Dict[str, str] = {"momentum_leaders": "paused since 2 Dec"}

# Equal-weight averages are shown only when at least this share of the settled
# picks has an equal-weight return (audit 2026-12-06 #9).
EW_MIN_COVERAGE = 0.8


def dedupe_picks(df: pd.DataFrame) -> pd.DataFrame:
    """One row per (logged_date, ticker), keeping the earliest logged_at (owner,
    2026-12-06): a name logged by several surfaces, or reopened the same day,
    is one pick, not several."""
    if df is None or df.empty or not {"logged_date", "ticker"} <= set(df.columns):
        return df
    order = "logged_at" if "logged_at" in df.columns else "logged_date"
    d = df.sort_values(order, kind="stable")
    if "source" in d.columns:   # a "watch, not a buy" card gives way to any call logged later that day
        d = d.loc[(d["source"] == "shadow_watch").sort_values(kind="stable").index] if d.index.is_unique else d
    return d.drop_duplicates(["logged_date", "ticker"], keep="first").sort_values(order, kind="stable")


def _ew_ok(n_ew: int, n: int) -> bool:
    return n > 0 and n_ew >= EW_MIN_COVERAGE * n


def _session_index(dates) -> np.ndarray:
    """NSE sessions from 2020-01-01 to each date (holidays excluded)."""
    d = pd.to_datetime(pd.Series(dates).astype(str), errors="coerce").values.astype("datetime64[D]")
    hol = np.array(sorted(NSE_HOLIDAYS), dtype="datetime64[D]")
    out = np.full(len(d), -1, dtype=int)
    ok = ~np.isnat(d)
    out[ok] = np.busday_count(_SESSION_EPOCH, d[ok], holidays=hol)
    return out


def _block_stats(df: pd.DataFrame, value_col: str, horizon_days: int) -> Dict[str, Any]:
    """Mean of per-block means of `value_col`, block win share (>0), its Wilson
    lower bound and a t-stat, with blocks of `horizon_days` sessions by
    logged_date. NaN values are ignored; t-stat needs 3+ blocks."""
    out = {"n_blocks": 0, "block_mean": np.nan, "block_win": np.nan,
           "block_wilson_lower": np.nan, "block_t": np.nan}
    if "logged_date" not in df.columns or value_col not in df.columns:
        return out
    d = df[["logged_date", value_col]].copy()
    d[value_col] = pd.to_numeric(d[value_col], errors="coerce")
    d = d[d[value_col].notna()]
    if d.empty:
        return out
    d["block"] = _session_index(d["logged_date"]) // max(1, int(horizon_days))
    # Audit 2026-12-06 #11: only the block's first logging date counts, so no
    # two blocks' windows overlap (later dates in a block share most of it).
    d["logged_date"] = d["logged_date"].astype(str)
    d = d[d["logged_date"] == d.groupby("block")["logged_date"].transform("min")]
    b = d.groupby("block")[value_col].mean()
    n = int(len(b))
    wins = int((b > 0).sum())
    out.update(n_blocks=n, block_mean=float(b.mean()), block_win=wins / n,
               block_wilson_lower=_wilson_lower(wins, n))
    if n >= 3 and float(b.std(ddof=1)) > 0:
        out["block_t"] = float(b.mean() / (b.std(ddof=1) / np.sqrt(n)))
    return out


_MIN_BLOCKS_FOR_READ = 8


def _evidence_label(s: Dict[str, Any]) -> str:
    """Plain-language read of block stats — descriptive, never advice."""
    n, t = s["n_blocks"], s["block_t"]
    if n < _MIN_BLOCKS_FOR_READ:
        return f"too early ({n} independent period{'s' if n != 1 else ''}; need {_MIN_BLOCKS_FOR_READ})"
    if np.isfinite(t) and t >= 2:
        return "ahead of the Nifty so far"
    if np.isfinite(t) and t <= -2:
        return "behind the Nifty so far"
    return "no clear edge vs the Nifty yet"


def live_scorecard(*, horizon_days: int = 5,
                   source: Optional[str] = "tomorrow_watchlist",
                   ledger: Optional[pd.DataFrame] = None) -> Dict[str, Any]:
    """Out-of-sample record of logged calls at one horizon.

    Each settled row's `edge` = direction x (return - Nifty return), where
    direction is +1 for BUY / STRONG BUY and -1 for AVOID (HOLD and
    unknown verdicts are left out); `edge_ew` is the same against the
    equal-weight average of the scan universe (ew_ret_{h}d). WATCH rows are
    not buys: they are kept out of all / bullish and scored as their own
    "watch (not a buy)" group. Returns
      summary  — rows for all / bullish / watch / bearish: picks, sessions, blocks,
                 mean edge, pick-level and block-level share ahead of the
                 Nifty, block Wilson lower bound, block t-stat, evidence label
      timeline — mean edge per log date
      pending  — calls logged but not yet settled at this horizon
      error    — None, or why the ledger couldn't be read
    """
    empty = {"summary": pd.DataFrame(), "timeline": pd.DataFrame(), "pending": 0,
             "error": None, "horizon_days": horizon_days}
    try:
        df = _ledger_or_read(ledger, source)
    except LedgerUnavailable as e:
        return {**empty, "error": str(e)}
    ret_c, nif_c = f"ret_{horizon_days}d", f"nifty_ret_{horizon_days}d"
    if df.empty or ret_c not in df.columns:
        return empty
    df = df.copy()
    df["direction"] = df["verdict"].map(_VERDICT_DIRECTION)
    df = df[df["direction"].notna()]
    df = dedupe_picks(df)
    ret = pd.to_numeric(df[ret_c], errors="coerce")
    nif = pd.to_numeric(df.get(nif_c), errors="coerce")
    ew = pd.to_numeric(df.get(f"ew_ret_{horizon_days}d"), errors="coerce")
    df["edge"] = df["direction"] * (ret - nif)
    df["edge_ew"] = df["direction"] * (ret - ew)
    pending = int((ret.isna() & ~is_retired(df)).sum())   # retired rows aren't waiting
    settled = df[df["edge"].notna()]
    # WATCH is "keep an eye on", not a buy: scored as its own group only.
    watch = settled["verdict"] == "WATCH"
    calls = settled[~watch]
    rows = []
    for side, g in (("all", calls), ("bullish", calls[calls["direction"] > 0]),
                    ("watch (not a buy)", settled[watch]),
                    ("bearish", calls[calls["direction"] < 0])):
        s = _block_stats(g, "edge", horizon_days)
        e_ew = g["edge_ew"].dropna()
        ew_ok = _ew_ok(len(e_ew), len(g))
        rows.append({
            "side": side, "picks": int(len(g)),
            "sessions": int(g["logged_date"].nunique()) if len(g) else 0,
            "independent_periods": s["n_blocks"],
            "mean_edge_pct": round(float(g["edge"].mean()), 2) if len(g) else np.nan,
            "picks_ahead_pct": round(float((g["edge"] > 0).mean()) * 100, 1) if len(g) else np.nan,
            "n_ew": int(len(e_ew)),
            "mean_edge_ew_pct": round(float(e_ew.mean()), 2) if ew_ok else np.nan,
            "picks_ahead_ew_pct": round(float((e_ew > 0).mean()) * 100, 1) if ew_ok else np.nan,
            "periods_ahead_pct": round(s["block_win"] * 100, 1) if s["n_blocks"] else np.nan,
            "periods_ahead_lower_pct": round(s["block_wilson_lower"] * 100, 1) if s["n_blocks"] else np.nan,
            "t_stat": round(s["block_t"], 2) if np.isfinite(s["block_t"]) else np.nan,
            "evidence": _evidence_label(s),
        })
    timeline = (calls.groupby("logged_date")
                .agg(picks=("edge", "size"), mean_edge_pct=("edge", "mean"))
                .reset_index().sort_values("logged_date"))
    timeline["mean_edge_pct"] = timeline["mean_edge_pct"].round(2)
    return {"summary": pd.DataFrame(rows), "timeline": timeline, "pending": pending,
            "error": None, "horizon_days": horizon_days}


def calibration_by(*, group_col: str, horizon_days: int,
                   source: Optional[str] = None,
                   ledger: Optional[pd.DataFrame] = None) -> pd.DataFrame:
    """
    Return one row per bucket with n / mean-return / win-rate / alpha /
    Wilson lower bound. Missing (unfilled) rows are excluded so the stats
    reflect only calls that have had time to play out.
    """
    try:
        # FIX CAL-LIMIT (audit 2026-10-03 #26): was limit=5000, which silently
        # dropped the oldest — i.e. the only matured — rows once the ledger grew.
        df = _ledger_or_read(ledger, source)
    except LedgerUnavailable as e:
        return _unavailable_frame(e)
    if df.empty:
        return pd.DataFrame()
    df = dedupe_picks(df)   # audit 2026-12-06 #6: one pick per day and ticker
    ret_col   = f"ret_{horizon_days}d"
    nifty_col = f"nifty_ret_{horizon_days}d"
    if ret_col not in df.columns:
        return pd.DataFrame()
    df = df[df[ret_col].notna()].copy()
    if df.empty:
        return pd.DataFrame()
    n_ret = df[nifty_col] if nifty_col in df.columns else pd.Series(np.nan, index=df.index)
    s_ret = df.get(f"sector_ret_{horizon_days}d", pd.Series(np.nan, index=df.index))
    out = _aggregate(df.rename(columns={ret_col: "ret_val"}).assign(n_ret_val=n_ret, s_ret_val=s_ret),
                     group_col=group_col, id_col="id")
    # FIX CAL-BLOCKS (audit #26): next to the day-clustered columns, the share
    # of non-overlapping horizon-length periods whose mean alpha beat NIFTY.
    alpha = ((pd.to_numeric(df[ret_col], errors="coerce") - pd.to_numeric(n_ret, errors="coerce"))
             * _direction_of(df))   # direction-aware: an AVOID wins when it lags the Nifty
    blk = []
    for key, g in df.assign(_alpha=alpha).groupby(group_col, dropna=False):
        s = _block_stats(g, "_alpha", horizon_days)
        blk.append({group_col: key, "n_periods": s["n_blocks"],
                    "period_win_vs_nifty": round(s["block_win"] * 100, 1) if s["n_blocks"] else np.nan,
                    "wilson_lower_periods_vs_nifty":
                        round(s["block_wilson_lower"] * 100, 1) if s["n_blocks"] else np.nan})
    if blk:
        out = out.merge(pd.DataFrame(blk), on=group_col, how="left")
    return out.sort_values("n", ascending=False)


def _day_stats(df: pd.DataFrame, group_col: str, *, alpha_col: str = "alpha",
               suffix: str = "nifty", days_col: str = "alpha_days") -> pd.DataFrame:
    """Day-clustered view: rows logged the same session share one market move,
    so they are ONE observation, not many. Per group: n_days (distinct
    logged_date), and the share of days whose mean alpha beat NIFTY with its
    Wilson lower bound computed over days, not rows."""
    win_c, wl_c = f"day_win_vs_{suffix}", f"wilson_lower_days_vs_{suffix}"
    cols = [group_col, "n_days", days_col, win_c, wl_c]
    if "logged_date" not in df.columns:
        return pd.DataFrame(columns=cols)
    daily = (df[df[alpha_col].notna()]
             .groupby([group_col, "logged_date"], dropna=False)[alpha_col].mean()
             .reset_index().rename(columns={alpha_col: "alpha"}))
    n_days = df.groupby(group_col, dropna=False)["logged_date"].nunique().rename("n_days")
    if daily.empty:
        out = n_days.reset_index()
        out[days_col] = 0
        out[win_c] = np.nan
        out[wl_c] = np.nan
        return out[cols]
    daily["day_win"] = (daily["alpha"] > 0).astype(int)
    g = daily.groupby(group_col, dropna=False).agg(
        **{days_col: ("day_win", "count")}, day_wins=("day_win", "sum")).reset_index()
    g[win_c] = g["day_wins"] / g[days_col]
    g[wl_c] = g.apply(lambda r: _wilson_lower(int(r["day_wins"]), int(r[days_col])), axis=1)
    out = n_days.reset_index().merge(g[[group_col, days_col, win_c, wl_c]],
                                     on=group_col, how="left")
    out[days_col] = out[days_col].fillna(0).astype(int)
    return out[cols]


def _sector_stats(df: pd.DataFrame, group_col: str) -> pd.DataFrame:
    """α vs the verdict's own sector basket: row-level and day-clustered."""
    d = df.copy()
    d["s_ret_val"] = pd.to_numeric(d["s_ret_val"], errors="coerce")
    d["alpha_sector"] = (d["ret_val"] - d["s_ret_val"]) * d.get("direction", 1.0)
    d["has_s"] = d["alpha_sector"].notna().astype(int)
    d["s_win"] = (d["alpha_sector"] > 0).astype(int)
    g = d.groupby(group_col, dropna=False).agg(
        mean_alpha_sector=("alpha_sector", "mean"),
        n_alpha_sector=("has_s", "sum"),
        s_wins=("s_win", "sum"),
    ).reset_index()
    g["win_vs_sector"] = g.apply(
        lambda r: r["s_wins"] / r["n_alpha_sector"] if r["n_alpha_sector"] > 0 else np.nan, axis=1)
    g["wilson_lower_vs_sector"] = g.apply(
        lambda r: _wilson_lower(int(r["s_wins"]), int(r["n_alpha_sector"]))
        if r["n_alpha_sector"] > 0 else np.nan, axis=1)
    days = _day_stats(d, group_col, alpha_col="alpha_sector", suffix="sector",
                      days_col="sector_days").drop(columns=["n_days"])
    g = g.merge(days, on=group_col, how="left").drop(columns=["s_wins"])
    g["mean_alpha_sector"] = g["mean_alpha_sector"].round(2)
    g["n_alpha_sector"] = g["n_alpha_sector"].astype(int)
    for c in ("win_vs_sector", "wilson_lower_vs_sector",
              "day_win_vs_sector", "wilson_lower_days_vs_sector"):
        g[c] = (g[c].astype(float) * 100).round(1)
    return g


def _aggregate(df: pd.DataFrame, *, group_col: str, id_col: str) -> pd.DataFrame:
    """Shared calibration aggregation over columns ret_val / n_ret_val.

    FIX LEDGER-ALPHA (2026-09-24):
      * alpha = ret - nifty_ret ONLY when the Nifty return exists; otherwise
        alpha is NaN ("unavailable") instead of silently falling back to the
        raw return (the old `.fillna(0)`), which credited market moves as
        skill. `n_alpha` counts rows with a usable alpha.
      * two win rates, labelled distinctly:
          win_rate      — raw: forward return > 0
          win_vs_nifty  — alpha > 0 (beat the index), over n_alpha rows
        each with its own Wilson lower bound.

    FIX CAL-DIRECTION (audit 2026-11-25 F3): a "win" follows the call's
    direction (_direction_of / _VERDICT_DIRECTION, as in live_scorecard):
    bullish rows win on return > 0 (alpha > 0), AVOID rows on return < 0
    (alpha < 0). HOLD / unknown verdicts count in n and the mean returns but
    not in any win rate; `n_directional` is the win-rate denominator.
    mean_ret / mean_alpha stay raw (not sign-flipped).
    """
    df = df.copy()
    # All-NULL columns arrive as object dtype (None), which pandas 2 refuses
    # to average — coerce so a group with no NIFTY returns yields NaN, not a crash.
    df["ret_val"] = pd.to_numeric(df["ret_val"], errors="coerce")
    df["n_ret_val"] = pd.to_numeric(df["n_ret_val"], errors="coerce")
    df["alpha"] = df["ret_val"] - df["n_ret_val"]          # NaN when Nifty missing
    df["direction"] = _direction_of(df)
    df["has_dir"] = (df["direction"].notna() & df["ret_val"].notna()).astype(int)
    df["is_win"] = ((df["ret_val"] * df["direction"]) > 0).astype(int)
    df["has_alpha"] = df["alpha"].notna().astype(int)
    df["alpha_signed"] = df["alpha"] * df["direction"]     # NaN when no direction
    df["has_alpha_dir"] = df["alpha_signed"].notna().astype(int)
    df["is_alpha_win"] = (df["alpha_signed"] > 0).astype(int)     # NaN > 0 is False
    out = df.groupby(group_col, dropna=False).agg(
        n=(id_col, "count"),
        mean_ret=("ret_val", "mean"),
        median_ret=("ret_val", "median"),
        mean_alpha=("alpha", "mean"),                       # skips NaN
        n_alpha=("has_alpha", "sum"),
        n_directional=("has_dir", "sum"),
        n_alpha_dir=("has_alpha_dir", "sum"),
        wins=("is_win", "sum"),
        alpha_wins=("is_alpha_win", "sum"),
    ).reset_index()
    out["win_rate"] = out.apply(
        lambda r: r["wins"] / r["n_directional"] if r["n_directional"] > 0 else np.nan, axis=1)
    out["wilson_lower_win"] = out.apply(
        lambda r: _wilson_lower(int(r["wins"]), int(r["n_directional"]))
        if r["n_directional"] > 0 else np.nan, axis=1)
    out["win_vs_nifty"] = out.apply(
        lambda r: (r["alpha_wins"] / r["n_alpha_dir"]) if r["n_alpha_dir"] > 0 else np.nan, axis=1)
    out["wilson_lower_vs_nifty"] = out.apply(
        lambda r: _wilson_lower(int(r["alpha_wins"]), int(r["n_alpha_dir"]))
        if r["n_alpha_dir"] > 0 else np.nan, axis=1)
    out["mean_ret"] = out["mean_ret"].round(2)
    out["median_ret"] = out["median_ret"].round(2)
    out["mean_alpha"] = out["mean_alpha"].round(2)
    out["win_rate"] = (out["win_rate"].astype(float) * 100).round(1)
    out["wilson_lower_win"] = (out["wilson_lower_win"].astype(float) * 100).round(1)
    out["n_directional"] = out["n_directional"].astype(int)
    out["win_vs_nifty"] = (out["win_vs_nifty"].astype(float) * 100).round(1)
    out["wilson_lower_vs_nifty"] = (out["wilson_lower_vs_nifty"].astype(float) * 100).round(1)
    out["n_alpha"] = out["n_alpha"].astype(int)
    # FIX CAL-DAYS (2026-09-29): day-clustered columns next to the row-level
    # ones — the row-level Wilson bounds treat same-day picks as independent.
    days = _day_stats(df, group_col, alpha_col="alpha_signed")
    out = out.merge(days, on=group_col, how="left")
    out["day_win_vs_nifty"] = (out["day_win_vs_nifty"].astype(float) * 100).round(1)
    out["wilson_lower_days_vs_nifty"] = (
        out["wilson_lower_days_vs_nifty"].astype(float) * 100).round(1)
    # Sector peer-basket baseline (2026-09-30) — only when the caller passed
    # s_ret_val (the verdict's own sector basket return over the same window).
    if "s_ret_val" in df.columns:
        out = out.merge(_sector_stats(df, group_col), on=group_col, how="left")
    return out.drop(columns=["alpha_wins", "n_alpha_dir"])


def tag_calibration(*, horizon_days: int, min_n: int = 5,
                    source: Optional[str] = None) -> pd.DataFrame:
    """
    Per-signal-tag win rate + mean forward return at `horizon_days`.

    Joins verdict_signal_tags → verdict_log → verdict_forward_returns so
    the same forward-return numbers already computed for verdict-level
    calibration are re-used per tag. Filters to tags with n >= min_n
    to avoid noisy rankings on singleton signals. `source` limits it to
    verdicts logged by one surface (e.g. 'tomorrow_watchlist').
    """
    ret_col   = f"ret_{horizon_days}d"
    nifty_col = f"nifty_ret_{horizon_days}d"
    try:
        ensure_schema()
        sql = _store._q(f"""
            SELECT t.tag,
                   v.id AS log_id,
                   v.logged_date,
                   v.verdict,
                   r.{ret_col}   AS ret_val,
                   r.{nifty_col} AS n_ret_val,
                   r.sector_ret_{horizon_days}d AS s_ret_val
            FROM verdict_signal_tags t
            JOIN verdict_log v ON v.id = t.verdict_log_id
            JOIN verdict_forward_returns r ON r.verdict_log_id = v.id
            WHERE r.{ret_col} IS NOT NULL{" AND v.source = ?" if source else ""}
        """)
        with _store._get_conn() as conn:
            df = read_sql_df(sql, conn, params=(source,) if source else ())
    except Exception as e:
        _log.warning("tag_calibration failed: %s: %s", type(e).__name__, e)
        return _unavailable_frame(LedgerUnavailable(e))

    if df.empty:
        return df
    agg = _aggregate(df, group_col="tag", id_col="log_id")
    agg = agg[agg["n"] >= min_n]
    return agg.sort_values("wilson_lower_win", ascending=False)


def shadow_pnl(*, horizon_days: int = 20, ledger: Optional[pd.DataFrame] = None) -> pd.DataFrame:
    """
    'What would you have made if you'd taken every BUY/STRONG BUY the model
    emitted?' Returns are close-to-close from the entry session's close;
    `price_when_logged` is the price the logging surface saw (often intraday),
    for reference only. Filters shadow-source rows with a positive-side verdict and a
    computed forward return for the horizon.
    """
    try:
        df = _ledger_or_read(ledger, "shadow_auto")
    except LedgerUnavailable as e:
        return _unavailable_frame(e)
    if df.empty:
        return df
    df = df[df["verdict"].isin(["BUY", "STRONG BUY"])].copy()
    ret_col   = f"ret_{horizon_days}d"
    nifty_col = f"nifty_ret_{horizon_days}d"
    if ret_col not in df.columns:
        return pd.DataFrame()
    df = df[df[ret_col].notna()].copy()
    if df.empty:
        return df
    # FIX LEDGER-ALPHA: alpha is NaN (unavailable) when Nifty return is missing.
    df["alpha"] = df[ret_col] - (df[nifty_col] if nifty_col in df.columns else np.nan)
    # Returns and alpha are close-to-close from the entry session (see
    # backfill_returns); the logged price is shown for reference only, under
    # a name that says so — it is NOT the base of return_{h}d_pct.
    keep = ["logged_date", "ticker", "verdict", "conviction", "horizon",
            "entry_price", f"price_{horizon_days}d", ret_col, nifty_col, "alpha",
            "primary_reason"]
    keep = [c for c in keep if c in df.columns]
    return df[keep].rename(columns={
        "entry_price":            "price_when_logged",
        f"price_{horizon_days}d": f"exit_{horizon_days}d",
        ret_col:                  f"return_{horizon_days}d_pct",
        nifty_col:                f"nifty_{horizon_days}d_pct",
    }).sort_values("logged_date", ascending=False)


# ─────────────────────────────────────────────────────────────────────────────
# Market-regime split + pre-registered decision rule (2026-09-29)
# ─────────────────────────────────────────────────────────────────────────────

BULLISH_VERDICTS = ("BUY", "STRONG BUY")
REGIME_LOOKBACK_SESSIONS = 20


# Ledger reads for the regime split and the decision rule must see EVERY row —
# a silently truncated sample would make a pre-registered test meaningless.
_FULL_LEDGER_LIMIT = 1_000_000


def _ledger_or_read(ledger: Optional[pd.DataFrame], source: Optional[str] = None) -> pd.DataFrame:
    """`ledger` (a full-ledger frame the caller already read, e.g. the
    Calibration page's cached copy, audit 2026-11-25 F4) narrowed to `source`;
    or, when None, a fresh full read (raises LedgerUnavailable on failure)."""
    if ledger is None:
        return load_ledger(source=source, limit=_FULL_LEDGER_LIMIT, on_error="raise")
    if source and "source" in ledger.columns:
        return ledger[ledger["source"] == source]
    return ledger


def _load_full_ledger(ledger: Optional[pd.DataFrame] = None) -> pd.DataFrame:
    """Every ledger row. Raises LedgerUnavailable when the read fails — an empty
    frame here must mean an empty ledger, never a failed read."""
    if ledger is not None:
        return ledger
    df = load_ledger(limit=_FULL_LEDGER_LIMIT, on_error="raise")
    if len(df) >= _FULL_LEDGER_LIMIT:
        _log.warning("verdict ledger read truncated at %d rows", _FULL_LEDGER_LIMIT)
    return df


def nifty_regime_at(nifty_df: Optional[pd.DataFrame], logged: _dt.date,
                    lookback: int = REGIME_LOOKBACK_SESSIONS) -> Optional[str]:
    """'Rising' / 'Falling' by NIFTY's trailing `lookback`-session return using
    only bars STRICTLY BEFORE `logged` — a verdict logged intraday couldn't
    know that day's close (no look-ahead). None if too little data."""
    if nifty_df is None or nifty_df.empty or "Close" not in nifty_df.columns:
        return None
    try:
        dates = pd.Series(nifty_df.index.date, index=nifty_df.index)
        close = pd.to_numeric(nifty_df.loc[dates < logged, "Close"], errors="coerce").dropna()
    except Exception:
        return None
    if len(close) <= lookback:
        return None
    ret = float(close.iloc[-1]) / float(close.iloc[-1 - lookback]) - 1.0
    return "Rising" if ret >= 0 else "Falling"


def regime_calibration(*, horizon_days: int, nifty_df: Optional[pd.DataFrame],
                       verdicts: tuple = BULLISH_VERDICTS,
                       source: Optional[str] = None,
                       ledger: Optional[pd.DataFrame] = None) -> pd.DataFrame:
    """Calibration for `verdicts` split by the NIFTY regime on the day each
    verdict was logged. Rows whose regime can't be determined are 'Unknown'.
    `source` limits it to verdicts logged by one surface."""
    try:
        df = _load_full_ledger(ledger)
    except LedgerUnavailable as e:
        return _unavailable_frame(e)
    if source and not df.empty and "source" in df.columns:
        df = df[df["source"] == source]
    ret_col, nifty_col = f"ret_{horizon_days}d", f"nifty_ret_{horizon_days}d"
    if df.empty or ret_col not in df.columns:
        return pd.DataFrame()
    df = dedupe_picks(df)
    df = df[df["verdict"].isin(verdicts) & df[ret_col].notna()].copy()
    if df.empty:
        return pd.DataFrame()
    cache: Dict[str, Optional[str]] = {}
    for d in df["logged_date"].astype(str).unique():
        try:
            cache[d] = nifty_regime_at(nifty_df, _dt.date.fromisoformat(d))
        except ValueError:
            cache[d] = None
    df["regime"] = df["logged_date"].astype(str).map(lambda d: cache.get(d) or "Unknown")
    n_ret = df[nifty_col] if nifty_col in df.columns else pd.Series(np.nan, index=df.index)
    s_ret = df.get(f"sector_ret_{horizon_days}d", pd.Series(np.nan, index=df.index))
    out = _aggregate(df.rename(columns={ret_col: "ret_val"}).assign(n_ret_val=n_ret, s_ret_val=s_ret),
                     group_col="regime", id_col="id")
    return out.sort_values("regime")


# Pre-registered pass/fail test, fixed BEFORE the 20-session sample matured so
# the result can't be cherry-picked afterwards. Changing it means changing
# REGISTERED_ON and saying why in the commit — never quietly.
#
# 2026-12-28 (owner): all three tests now compare with the average stock of the
# scan universe (ew_ret_{h}d), not the Nifty, which holds only the 50 largest
# companies. Switched AFTER results were visible, so the page says so and keeps
# the Nifty reading in small print. Floors and thresholds are unchanged. Result
# keys ending "_vs_nifty" are historic names: they hold rule["benchmark"].
BENCHMARKS = {"avg_stock": ("ew_ret_{h}d", "the average stock"), "nifty": ("nifty_ret_{h}d", "the Nifty")}

DECISION_RULE: Dict[str, Any] = {
    "registered_on": "2026-12-28",
    "benchmark": "avg_stock",
    "horizon_days": 20,
    "verdicts": BULLISH_VERDICTS,
    "min_verdicts": 150,
    # 20 -> 30 (same day, before any sample neared the floor): at a
    # 20-session horizon nearby days share most of their window, so 20 days
    # is only a few independent observations.
    "min_days": 30,
    # day-clustered Wilson lower bound on "the day's picks beat the benchmark", in %
    "threshold_pct": 50.0,
}


# Second pre-registered test, first registered 2026-10-02 BEFORE any verdict logged in a
# rising NIFTY had a 20-session outcome reviewed. Why: the 5y replay
# (docs/DECAY_ATTRIBUTION_2026-10-01.md) found the score's edge only in rising
# markets, while the live ledger so far was logged almost entirely in a falling
# one. Same bar as DECISION_RULE, restricted to verdicts whose logging day was
# 'Rising' by nifty_regime_at (point-in-time). Frozen by
# test_registered_rising_rule_is_frozen. DECISION_RULE itself is unchanged.
DECISION_RULE_RISING: Dict[str, Any] = dict(DECISION_RULE, regime="Rising")


def on_nifty(rule: Dict[str, Any]) -> Dict[str, Any]:
    """The same test read against the Nifty, for the small print."""
    return dict(rule, benchmark="nifty")


def benchmark_name(rule: Dict[str, Any]) -> str:
    return BENCHMARKS[rule.get("benchmark", "avg_stock")][1]


def evaluate_decision_rule(rule: Optional[Dict[str, Any]] = None,
                           nifty_df: Optional[pd.DataFrame] = None,
                           ledger: Optional[pd.DataFrame] = None) -> Dict[str, Any]:
    """Evaluate DECISION_RULE on the current ledger.

    status: 'insufficient' (verdicts / days WITH a benchmark return below
                            min_verdicts / min_days),
            'met' (day-clustered Wilson lower vs the benchmark > threshold),
            'not_met' otherwise,
            'unavailable' (the ledger couldn't be read; `error` names the
                           exception type — counts are unknown, not zero).
            Descriptive only — an evidence check on the
            model's own past calls, not a recommendation.
    """
    rule = rule or DECISION_RULE
    h = int(rule["horizon_days"])
    res: Dict[str, Any] = {"status": "insufficient", "n": 0, "n_days": 0,
                           "wilson_lower_days_vs_nifty": None,
                           "day_win_vs_nifty": None, "mean_alpha": None, "rule": rule,
                           "n_alpha": 0, "alpha_days": 0, "error": None}
    try:
        df = _load_full_ledger(ledger)
    except LedgerUnavailable as e:
        res.update(status="unavailable", error=e.error_type)
        return res
    ret_col = f"ret_{h}d"
    bench_col = BENCHMARKS[rule.get("benchmark", "avg_stock")][0].format(h=h)
    if df.empty or ret_col not in df.columns:
        return res
    # Audit 2026-12-06 #2 (owner choices): paused Momentum Leaders rows are left
    # out, and each pick counts once per (logged_date, ticker), earliest first.
    if "source" in df.columns:
        df = df[~df["source"].isin(PAUSED_SOURCES)]
    df = dedupe_picks(df)
    df = df[df["verdict"].isin(rule["verdicts"]) & df[ret_col].notna()].copy()
    if rule.get("regime"):
        # Regime-restricted rule: keep only verdicts logged on a day of that
        # NIFTY regime. Without NIFTY history nothing can be tagged → insufficient.
        days = {d: None for d in df["logged_date"].astype(str).unique()}
        for d in days:
            try:
                days[d] = nifty_regime_at(nifty_df, _dt.date.fromisoformat(d))
            except ValueError:
                pass
        df = df[df["logged_date"].astype(str).map(days) == rule["regime"]]
    if df.empty:
        return res
    n_ret = df[bench_col] if bench_col in df.columns else pd.Series(np.nan, index=df.index)
    agg = _aggregate(df.rename(columns={ret_col: "ret_val"}).assign(n_ret_val=n_ret, pooled="all"),
                     group_col="pooled", id_col="id")
    row = agg.iloc[0]
    res.update(n=int(row["n"]), n_days=int(row["n_days"]),
               n_alpha=int(row["n_alpha"]), alpha_days=int(row["alpha_days"]),
               wilson_lower_days_vs_nifty=_none_if_nan(row["wilson_lower_days_vs_nifty"]),
               day_win_vs_nifty=_none_if_nan(row["day_win_vs_nifty"]),
               mean_alpha=_none_if_nan(row["mean_alpha"]))
    # Floors count only verdicts/days WITH a benchmark return — those are the
    # only ones the Wilson bound is computed over.
    if res["n_alpha"] < rule["min_verdicts"] or res["alpha_days"] < rule["min_days"]:
        return res
    wl = res["wilson_lower_days_vs_nifty"]
    res["status"] = "met" if wl is not None and wl > rule["threshold_pct"] else "not_met"
    return res


def _none_if_nan(v: Any) -> Optional[float]:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if np.isnan(f) else f


# ─────────────────────────────────────────────────────────────────────────────
# Plain-language read of the registered test, and a weekly report card
# ─────────────────────────────────────────────────────────────────────────────

def plain_summary(res: Dict[str, Any], *, pending_days: int = 0) -> Dict[str, Any]:
    """One-glance reading of evaluate_decision_rule()'s result for a non-expert.

    pending_days: distinct days with bullish verdicts already logged whose
    horizon return hasn't matured yet. They count toward the day floor once
    they mature, so they shorten the wait. Descriptive only, never advice.
    """
    rule = res.get("rule") or DECISION_RULE
    h, need_v, need_d = int(rule["horizon_days"]), int(rule["min_verdicts"]), int(rule["min_days"])
    have_v, have_d = int(res.get("n_alpha") or 0), int(res.get("alpha_days") or 0)
    win = res.get("day_win_vs_nifty")
    vs = benchmark_name(rule)
    so_far = (f"So far, the day's bullish picks beat {vs} on {win:.0f}% of the "
              f"{have_d} scored days." if win is not None and have_d else "")
    out: Dict[str, Any] = {
        "state": "too_early", "picks": have_v, "picks_needed": need_v,
        "days": have_d, "days_needed": need_d,
        "picks_progress": min(1.0, have_v / need_v) if need_v else 1.0,
        "days_progress": min(1.0, have_d / need_d) if need_d else 1.0,
        "so_far": so_far, "horizon_days": h,
    }
    status = res.get("status")
    if status == "unavailable":
        out.update(state="unavailable", headline="Couldn't read the results right now.",
                   detail="The database didn't answer; reload in a minute. Counts are unknown, not zero.")
    elif status == "met":
        out.update(state="passing",
                   headline=f"Passing: the bullish picks beat {vs} more often than luck would explain.",
                   detail=f"Checked {h} sessions after each pick. Past calls only; not a forecast or advice.")
    elif status == "not_met":
        out.update(state="failing",
                   headline=f"Not passing: the bullish picks haven't beaten {vs} reliably.",
                   detail=(f"Enough data is in, but over {h} sessions the picks did not beat {vs} "
                           "more often than chance. Past calls only."))
    else:
        short = max(0, need_d - have_d)
        if short and pending_days >= short:
            wait = (f"Enough days are already logged; they finish their {h}-session window over "
                    "the next few weeks.")
        elif short:
            wait = (f"About {short - pending_days} more trading days of picks are needed, then "
                    f"{h} sessions for each to finish.")
        else:
            wait = f"{need_v - have_v} more scored picks are needed."
        out.update(headline="Too early to tell. No conclusion either way yet.", detail=wait)
    return out


WEEK_SECTOR_MIN_NAMES = 3       # a sector needs this many scored names to be listed


def week_scorecard(rows: pd.DataFrame, price_now: Dict[str, float],
                   nifty_close: pd.Series, nifty_now: Optional[float], *,
                   verdicts: Optional[tuple] = BULLISH_VERDICTS,
                   direction: int = 1,
                   sector_of: Optional[Callable[[str], str]] = None) -> Optional[Dict[str, Any]]:
    """How this week's reads moved since they were logged.

    rows: ledger rows (ticker, logged_date, entry_price, verdict) for the week.
    `verdicts` keeps only those verdicts (None keeps every row: a list's own
    membership is the call). One row per ticker (its first log of the week).
    The Nifty leg is its close on the log date (or the last session before) to
    nifty_now. `direction` is +1 for an up-call, -1 for a down-call: `hits`
    counts names that beat (up) or lagged (down) the Nifty, and best/worst rank
    by the move in the flagged direction. `sector_of` (ticker -> sector name)
    adds `sectors`: one entry per sector with at least WEEK_SECTOR_MIN_NAMES
    scored names (unmapped "Other" left out), ordered by average move vs the
    Nifty, so a week carried by one or two sectors is visible. Returns None
    when nothing can be scored. Descriptive only.
    """
    if rows is None or rows.empty:
        return None
    df = rows[rows["verdict"].isin(verdicts)].copy() if verdicts else rows.copy()
    df = df.sort_values("logged_date").drop_duplicates("ticker", keep="first")
    nifty_close = nifty_close.dropna().sort_index() if nifty_close is not None else pd.Series(dtype=float)
    out_rows = []
    for _, r in df.iterrows():
        try:
            entry, now = float(r["entry_price"]), float(price_now.get(r["ticker"]) or 0)
        except (TypeError, ValueError):
            continue
        if entry <= 0 or now <= 0:
            continue
        move = (now / entry - 1) * 100
        nifty_move = None
        if nifty_now and not nifty_close.empty:
            past = nifty_close[nifty_close.index <= pd.Timestamp(str(r["logged_date"]))]
            if not past.empty and float(past.iloc[-1]) > 0:
                nifty_move = (float(nifty_now) / float(past.iloc[-1]) - 1) * 100
        out_rows.append({"ticker": r["ticker"], "move": move, "nifty_move": nifty_move})
    if not out_rows:
        return None
    sectors: List[Dict[str, Any]] = []
    if sector_of is not None:
        groups: Dict[str, List[float]] = {}
        for x in out_rows:
            if x["nifty_move"] is None:
                continue
            try:
                sec = sector_of(x["ticker"])
            except Exception:
                sec = None
            if sec and sec != "Other":
                groups.setdefault(sec, []).append(x["move"] - x["nifty_move"])
        sectors = sorted(({"sector": k, "n": len(v), "mean_edge": float(np.mean(v))}
                          for k, v in groups.items() if len(v) >= WEEK_SECTOR_MIN_NAMES),
                         key=lambda d: -d["mean_edge"])
    moves = [x["move"] for x in out_rows]
    edges = [x["move"] - x["nifty_move"] for x in out_rows if x["nifty_move"] is not None]
    sign = -1 if direction < 0 else 1
    ranked = sorted(out_rows, key=lambda x: -sign * x["move"])
    return {
        "n": len(out_rows),
        "direction": sign,
        "mean_move": float(np.mean(moves)),
        "median_move": float(np.median(moves)),
        "sectors": sectors,
        "up": sum(m > 0 for m in moves),
        "mean_edge": float(np.mean(edges)) if edges else None,
        "ahead": sum(e > 0 for e in edges),
        "hits": sum(sign * e > 0 for e in edges),
        "n_edge": len(edges),
        "best": ranked[:3],
        "worst": ranked[-3:][::-1] if len(ranked) > 3 else [],
    }



# ─────────────────────────────────────────────────────────────────────────────
# Results by list (2026-11-09): each surface judged on its own
# ─────────────────────────────────────────────────────────────────────────────
# The registered DECISION_RULE pools bullish reads from every surface. These
# helpers grade each LIST separately — Top Picks, Momentum Leaders and each
# Tomorrow's Watchlist bucket — so one list can't hide behind another. They are
# descriptive and never feed DECISION_RULE / DECISION_RULE_RISING.

ROUND_TRIP_COST_PCT = 0.25      # brokerage + taxes + slippage, entry and exit, in %
LIST_MIN_DAYS = 10              # below this many scored days a rate reads "too early"

# Tomorrow's Watchlist bucket (its "tw:<bucket>" tag) -> (label, direction).
# Direction +1: a hit is the stock beating the Nifty. Direction -1 (breakdown,
# bearish reversal): a hit is the stock LAGGING the Nifty over the window.
TW_BUCKETS: Dict[str, Tuple[str, int]] = {
    "breakout":      ("Breakout setups", 1),
    "reversal_bull": ("Bullish reversals", 1),
    "breakdown":     ("Breakdown risk", -1),
    "reversal_bear": ("Bearish reversals", -1),
}

# (list_key, label, direction) in display order. Direction None = taken from
# each row's verdict (_VERDICT_DIRECTION); HOLD and unknown verdicts drop out.
_LISTS: Tuple[Tuple[str, str, Optional[int]], ...] = (
    ("shadow_auto", "Top Picks", 1),
    ("shadow_watch", "Top Picks", 1),       # shown as "watch": gets the "Watch (not a buy)" suffix
    ("momentum_leaders", "Momentum Leaders", 1),
    *((f"tomorrow_watchlist:{b}", f"Tomorrow's Watchlist · {lab}", d) for b, (lab, d) in TW_BUCKETS.items()),
    ("tomorrow_watchlist:", "Tomorrow's Watchlist · bucket not recorded", None),
    ("analyze_page", "Analyze Stock views (ad hoc)", None),
)
_HIT_TEXT = {1: "Beat the Nifty", -1: "Lagged the Nifty", None: "By each read's direction"}


def with_list_buckets(df: pd.DataFrame) -> pd.DataFrame:
    """`df` plus a `bucket` column: the Tomorrow's Watchlist bucket of each
    tomorrow_watchlist row (from its 'tw:' tag; NaN for other sources and for
    picks logged before buckets were tagged). Never raises."""
    if df is None or df.empty or "id" not in df.columns or "source" not in df.columns:
        return df
    out = df.copy()
    tw = out["source"] == "tomorrow_watchlist"
    out["bucket"] = out["id"].map(tw_buckets(out.loc[tw, "id"].tolist())) if tw.any() else np.nan
    return out


def is_backfilled(df: pd.DataFrame) -> pd.Series:
    """Boolean mask of rows rebuilt after the fact (backfilled = 1). Rows from
    before the column existed, and frames without it, read as live."""
    if df is None or "backfilled" not in getattr(df, "columns", ()):
        return pd.Series(False, index=getattr(df, "index", None), dtype=bool)
    return pd.to_numeric(df["backfilled"], errors="coerce").fillna(0).astype(int) == 1


def rebuilt_days(df: pd.DataFrame) -> List[str]:
    """Sorted distinct logged_date values of backfilled rows in `df`."""
    if df is None or getattr(df, "empty", True) or "logged_date" not in df.columns:
        return []
    return sorted(df.loc[is_backfilled(df), "logged_date"].astype(str).unique().tolist())


def _list_key(source: Any, bucket: Any) -> str:
    if source == "tomorrow_watchlist":
        return f"tomorrow_watchlist:{bucket if isinstance(bucket, str) and bucket else ''}"
    return str(source)


WATCH_LIST_SUFFIX = ":watch"


def _list_frame(rows: pd.DataFrame) -> pd.DataFrame:
    """Rows tagged with list_key / list / direction, deduped to one row per
    (list, session, ticker) — a name repeated in one list on one day is one pick."""
    d = rows.copy()
    bucket = d["bucket"] if "bucket" in d.columns else pd.Series(np.nan, index=d.index)
    d["list_key"] = [_list_key(s, b) for s, b in zip(d["source"], bucket)]
    meta = {k: (lab, dr) for k, lab, dr in _LISTS}
    d["list"] = d["list_key"].map(lambda k: meta.get(k, (str(k).replace("_", " ").title(), None))[0])
    fixed = pd.to_numeric(d["list_key"].map(lambda k: meta.get(k, (None, None))[1]), errors="coerce")
    verdict = d["verdict"] if "verdict" in d.columns else pd.Series(None, index=d.index)
    d["direction"] = fixed.fillna(pd.to_numeric(verdict.map(_VERDICT_DIRECTION), errors="coerce"))
    d = d[d["direction"].notna()]
    # WATCH is not a buy (owner, 2026-12-02): its rows form their own list
    # next to the one they came from, so they never sit in a buy hit-rate.
    w = verdict.reindex(d.index).astype(str).str.strip().str.upper() == "WATCH"
    d.loc[w, "list_key"] = d.loc[w, "list_key"] + WATCH_LIST_SUFFIX
    d.loc[w, "list"] = d.loc[w, "list"] + " · Watch (not a buy)"
    order = "logged_at" if "logged_at" in d.columns else "logged_date"
    return d.sort_values(order).drop_duplicates(["list_key", "logged_date", "ticker"], keep="first")


def results_by_list(rows: pd.DataFrame, horizons: Tuple[int, ...] = (5, 20), *,
                    cost_pct: float = ROUND_TRIP_COST_PCT, entry: str = "close",
                    min_days: int = LIST_MIN_DAYS) -> pd.DataFrame:
    """One row per list (Top Picks, Momentum Leaders, each Tomorrow's Watchlist
    bucket; Analyze Stock ad-hoc views last) with, per horizon h:

      picks_{h}            settled picks (deduped per list, day and ticker)
      days_{h}             distinct logging days among them
      hit_pct_{h}          share of DAYS whose picks, on average, went the
                           flagged way vs the Nifty by more than `cost_pct`
                           (day-clustered: same-day picks share one market move)
      hit_lower_pct_{h}    Wilson 95% lower bound of that share, over days
      avg_vs_nifty_{h}     mean direction x (return - Nifty return), gross, in %
      avg_vs_nifty_net_{h} the same after one round trip of `cost_pct`
      avg_vs_all_{h}       mean direction x (return - equal-weight universe
                           return, ew_ret_{h}d), gross, in %
      status_{h}           'too early' (days < min_days; rates left blank),
                           'scored', or 'no data'

    Direction: up-lists (Top Picks, Momentum Leaders, breakout, bullish
    reversal) score a hit when the stock beat the Nifty; down-lists (breakdown,
    bearish reversal) when it lagged the Nifty. Rows without a direction
    (HOLD, unknown verdicts) are left out.

    `rows` are ledger rows (source, logged_date, ticker, verdict, ret_{h}d,
    nifty_ret_{h}d, optional bucket from with_list_buckets). Returns are
    close-to-close from the close of the logging session — the only basis the
    ledger stores. entry='next_open' is accepted but falls back to 'close'
    until next-session opens are recorded; df.attrs['entry_basis'] says which
    basis was used. Pure: no I/O. Descriptive only, never advice.
    """
    if entry not in ("close", "next_open"):
        raise ValueError(f"entry must be 'close' or 'next_open', not {entry!r}")
    cols = ["list", "list_key", "hit_means", "picks_logged", "days_logged"]
    for h in horizons:
        cols += [f"picks_{h}", f"days_{h}", f"hit_pct_{h}", f"hit_lower_pct_{h}",
                 f"avg_vs_nifty_{h}", f"avg_vs_nifty_net_{h}", f"avg_vs_all_{h}", f"status_{h}"]
    attrs = {"entry_basis": "close", "entry_requested": entry, "cost_pct": cost_pct,
             "rebuilt_days": rebuilt_days(rows)}   # backfilled sessions included here
    empty = pd.DataFrame(columns=cols)
    empty.attrs.update(attrs)
    if rows is None or rows.empty or not {"source", "logged_date", "ticker"} <= set(rows.columns):
        return empty
    d = _list_frame(rows)
    if d.empty:
        return empty
    order = {k: i for i, (k, _, _) in enumerate(_LISTS)}
    out = []
    for key, g in sorted(d.groupby("list_key"), key=lambda kv: (
            order.get(kv[0].removesuffix(WATCH_LIST_SUFFIX), len(order) - 1.5), kv[0])):
        dirs = {int(x) for x in g["direction"].unique()}
        row: Dict[str, Any] = {"list": g["list"].iloc[0], "list_key": key,
                               "hit_means": _HIT_TEXT[dirs.pop()] if len(dirs) == 1 else _HIT_TEXT[None],
                               "picks_logged": int(len(g)), "days_logged": int(g["logged_date"].nunique())}
        for h in horizons:
            ret = pd.to_numeric(g.get(f"ret_{h}d"), errors="coerce")
            nif = pd.to_numeric(g.get(f"nifty_ret_{h}d"), errors="coerce")
            ew = pd.to_numeric(g.get(f"ew_ret_{h}d"), errors="coerce")
            s = g.assign(edge=g["direction"] * (ret - nif), edge_ew=g["direction"] * (ret - ew))
            s = s[s["edge"].notna()].assign(grp=key)
            s = s.assign(net=s["edge"] - cost_pct)
            n_days = int(s["logged_date"].nunique())
            too_early = not s.empty and n_days < min_days
            ew_ok = _ew_ok(int(s["edge_ew"].notna().sum()), len(s))
            row.update({f"picks_{h}": int(len(s)), f"days_{h}": n_days,
                        f"hit_pct_{h}": np.nan, f"hit_lower_pct_{h}": np.nan,
                        # Audit 2026-12-06 #8/#9: no averages while too early, and
                        # vs-all only with >= EW_MIN_COVERAGE equal-weight coverage.
                        f"avg_vs_nifty_{h}": round(float(s["edge"].mean()), 2)
                        if len(s) and not too_early else np.nan,
                        f"avg_vs_nifty_net_{h}": round(float(s["net"].mean()), 2)
                        if len(s) and not too_early else np.nan,
                        f"avg_vs_all_{h}": round(float(s["edge_ew"].mean()), 2)
                        if ew_ok and not too_early else np.nan,
                        f"status_{h}": "no data" if s.empty else
                        ("too early" if n_days < min_days else "scored")})
            if row[f"status_{h}"] == "scored":
                ds = _day_stats(s, "grp", alpha_col="net").iloc[0]
                row[f"hit_pct_{h}"] = round(float(ds["day_win_vs_nifty"]) * 100, 1)
                row[f"hit_lower_pct_{h}"] = round(float(ds["wilson_lower_days_vs_nifty"]) * 100, 1)
        out.append(row)
    res = pd.DataFrame(out, columns=cols)
    res.attrs.update(attrs)
    return res


# Pre-registered Tomorrow's Watchlist test, registered 2026-11-09 BEFORE any
# watchlist pick logged since the Actions outage ended (4 Nov) had a 5-session
# outcome reviewed. Separate from DECISION_RULE / DECISION_RULE_RISING, which
# it neither reads nor changes. Frozen by test_watchlist_rule_is_frozen; changing
# it means a new registered_on and a reason in the commit — never quietly.
WATCHLIST_RULE: Dict[str, Any] = {
    "registered_on": "2026-12-28",        # benchmark switched, see DECISION_RULE
    "benchmark": "avg_stock",
    "source": "tomorrow_watchlist",
    "buckets": tuple(TW_BUCKETS),         # every bucket, pooled, direction-aware
    "logged_from": "2026-11-04",          # first session after the logging gap
    "horizon_days": 5,
    "min_verdicts": 100,
    "min_days": 30,
    "cost_pct": ROUND_TRIP_COST_PCT,      # one round trip, deducted from every pick
    # day-clustered Wilson lower bound on "the day's picks went the flagged way
    # vs the benchmark by more than the cost", in %
    "threshold_pct": 50.0,
    "entry": "close",                     # close of the logging session (after-close list)
}


def evaluate_watchlist_rule(rows: pd.DataFrame,
                            rule: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Evaluate WATCHLIST_RULE on ledger rows carrying a `bucket` column
    (with_list_buckets). Pure. Picks without a recorded bucket are left out —
    their direction is unknown. A name in two buckets on one day counts once.
    Backfilled rows (rebuilt after the fact, backfilled = 1) are left out too:
    the pre-registered test counts only picks logged live. `excluded_backfilled`
    says how many were dropped.

    status: 'too_early' (picks / days below the floors), 'pass' (day-clustered
    Wilson lower bound above the threshold), 'fail' otherwise. `summary` is one
    plain-language sentence. Descriptive only — a check on past model output.
    """
    rule = rule or WATCHLIST_RULE
    h = int(rule["horizon_days"])
    res: Dict[str, Any] = {"status": "too_early", "rule": rule, "picks": 0, "days": 0,
                           "hit_pct": None, "hit_lower_pct": None, "avg_vs_nifty_net": None,
                           "pending_days": 0, "excluded_backfilled": 0}
    d = pd.DataFrame() if rows is None else rows
    if not d.empty and {"source", "logged_date", "ticker"} <= set(d.columns):
        _bf = is_backfilled(d)
        res["excluded_backfilled"] = int((_bf & (d["source"] == rule["source"])).sum())
        d = d[~_bf]
        if "bucket" not in d.columns:
            d = d.assign(bucket=np.nan)
        d = d[(d["source"] == rule["source"]) & d["bucket"].isin(rule["buckets"])
              & (d["logged_date"].astype(str) >= str(rule["logged_from"]))]
    else:
        d = pd.DataFrame()
    if not d.empty:
        d = _list_frame(d).assign(list_key="watchlist")      # pool every bucket
        d = d.drop_duplicates(["logged_date", "ticker"], keep="first")
        ret = pd.to_numeric(d.get(f"ret_{h}d"), errors="coerce")
        col = BENCHMARKS[rule.get("benchmark", "avg_stock")][0].format(h=h)
        ref = pd.to_numeric(d.get(col, pd.Series(np.nan, index=d.index)), errors="coerce")
        d = d.assign(net=d["direction"] * (ret - ref) - float(rule["cost_pct"]))
        s = d[d["net"].notna()]
        res["pending_days"] = int(d.loc[d["net"].isna(), "logged_date"].nunique())
        res.update(picks=int(len(s)), days=int(s["logged_date"].nunique()))
        if not s.empty:
            ds = _day_stats(s, "list_key", alpha_col="net").iloc[0]
            res.update(hit_pct=round(float(ds["day_win_vs_nifty"]) * 100, 1),
                       hit_lower_pct=round(float(ds["wilson_lower_days_vs_nifty"]) * 100, 1),
                       avg_vs_nifty_net=round(float(s["net"].mean()), 2))
    need_v, need_d = int(rule["min_verdicts"]), int(rule["min_days"])
    if res["picks"] >= need_v and res["days"] >= need_d:
        res["status"] = "pass" if (res["hit_lower_pct"] or 0) > rule["threshold_pct"] else "fail"
    bar = (f"over {h} sessions, after a {rule['cost_pct']:.2f}% round-trip cost, the cautious "
           f"estimate of days the list went the flagged way vs {benchmark_name(rule)} must be above "
           f"{rule['threshold_pct']:.0f}%")
    if res["status"] == "too_early":
        res["summary"] = (f"Too early to tell: {res['picks']} of {need_v} scored picks over "
                          f"{res['days']} of {need_d} days. The bar: {bar}.")
    elif res["status"] == "pass":
        res["summary"] = (f"Passing: the cautious estimate is {res['hit_lower_pct']:.0f}% of days, "
                          f"above {rule['threshold_pct']:.0f}%. Past picks only; not a forecast.")
    else:
        res["summary"] = (f"Not passing: the cautious estimate is {res['hit_lower_pct']:.0f}% of days, "
                          f"not above {rule['threshold_pct']:.0f}%. Past picks only.")
    return res


_BULLISH_TW = tuple(b for b, (_, dr) in TW_BUCKETS.items() if dr > 0)
_BEARISH_TW = tuple(b for b, (_, dr) in TW_BUCKETS.items() if dr < 0)


def week_scorecard_by_list(rows: pd.DataFrame, price_now: Dict[str, float],
                           nifty_close: pd.Series, nifty_now: Optional[float], *,
                           sector_of: Optional[Callable[[str], str]] = None) -> Optional[Dict[str, Any]]:
    """The Friday report card split by list: 'top_picks' (source shadow_auto,
    every card), 'watchlist_up' (breakout + bullish reversal) and
    'watchlist_down' (breakdown + bearish reversal, judged as down-calls).
    `rows` need a `bucket` column for watchlist rows (with_list_buckets).
    Each value is a week_scorecard() dict or None; returns None when all are.
    `sector_of` is passed to the Top Picks card only (its sector split)."""
    if rows is None or rows.empty or "source" not in rows.columns:
        return None
    bucket = rows["bucket"] if "bucket" in rows.columns else pd.Series(np.nan, index=rows.index)
    tw = rows["source"] == "tomorrow_watchlist"
    out = {
        "top_picks": week_scorecard(rows[rows["source"] == "shadow_auto"], price_now,
                                    nifty_close, nifty_now, verdicts=None, sector_of=sector_of),
        "watchlist_up": week_scorecard(rows[tw & bucket.isin(_BULLISH_TW)], price_now,
                                       nifty_close, nifty_now, verdicts=None),
        "watchlist_down": week_scorecard(rows[tw & bucket.isin(_BEARISH_TW)], price_now,
                                         nifty_close, nifty_now, verdicts=None, direction=-1),
    }
    return out if any(out.values()) else None


# ─────────────────────────────────────────────────────────────────────────────
# Last few trading days (owner, 2026-12-13): a quick read of recent BUY calls
# ─────────────────────────────────────────────────────────────────────────────

def recent_closes(since: _dt.date) -> pd.DataFrame:
    """Stored NSE bhavcopy closes (symbol, date, close) for the scan universe
    from `since` on. No network; empty frame when the table is missing or the
    read fails."""
    try:
        from data.universe import get_universe
        syms = sorted({t.replace(".NS", "") for t in get_universe(UNIVERSE_LEVEL)})
        ph = ",".join(["?"] * len(syms))
        with _store._get_conn() as conn:
            return read_sql_df(_store._q(
                f"SELECT symbol, date, close FROM nse_delivery_daily "
                f"WHERE date >= ? AND symbol IN ({ph})"), conn, params=(since.isoformat(), *syms))
    except Exception as e:
        _log.warning("recent_closes failed: %s: %s", type(e).__name__, e)
        return pd.DataFrame(columns=["symbol", "date", "close"])


def last_days_buy_table(ledger: pd.DataFrame, closes: pd.DataFrame, *, n_days: int = 5,
                        cost_pct: float = ROUND_TRIP_COST_PCT) -> pd.DataFrame:
    """One row per call date (newest first) for the last `n_days` dates with a
    BUY / STRONG BUY call: calls (one per ticker per day), how many are up
    since the call, average % since the call after the round-trip cost, the
    average stock over the same days (equal-weight universe, from the entry
    session's close to the latest stored close) and the best / worst name.
    "Now" is each name's latest stored close in `closes` (symbol, date, close).
    WATCH / AVOID and paused sources are left out. Descriptive only."""
    cols = ["Date", "BUY calls", "Up since call", "Avg % after charges",
            "Average stock %", "Best", "Worst"]
    if ledger is None or ledger.empty or not {"verdict", "logged_date", "ticker"} <= set(ledger.columns):
        return pd.DataFrame(columns=cols)
    df = ledger[ledger["verdict"].isin(BULLISH_VERDICTS)
                & ~ledger.get("source", pd.Series("", index=ledger.index)).isin(PAUSED_SOURCES)]
    df = dedupe_picks(df.assign(logged_date=df["logged_date"].astype(str).str[:10]))
    if df.empty:
        return pd.DataFrame(columns=cols)
    price_now: Dict[str, float] = {}
    last_close = None
    if closes is not None and not closes.empty:
        c = closes.assign(date=pd.to_datetime(closes["date"]).dt.date).sort_values("date")
        last = c.dropna(subset=["close"]).groupby("symbol")["close"].last()
        price_now = {f"{s}.NS": float(v) for s, v in last.items()}
        price_now.update({s: float(v) for s, v in last.items()})   # tickers stored without .NS
        last_close = c["date"].max()

    def _name(x):
        return f"{str(x['ticker']).replace('.NS', '')} {x['move'] - cost_pct:+.1f}%"

    out = []
    for day in sorted(df["logged_date"].unique(), reverse=True)[:n_days]:
        g = df[df["logged_date"] == day]
        sc = week_scorecard(g, price_now, None, None)
        ew = None
        if last_close is not None:
            try:
                from analysis.sector_baskets import equal_weight_return
                ew = equal_weight_return(closes, _entry_session(_dt.date.fromisoformat(day)), last_close)
            except Exception:
                ew = None
        out.append({
            "Date": day, "BUY calls": int(len(g)),
            "Up since call": f"{sc['up']} of {sc['n']}" if sc else "—",
            "Avg % after charges": round(sc["mean_move"] - cost_pct, 2) if sc else np.nan,
            "Average stock %": round(ew, 2) if ew is not None else np.nan,
            "Best": _name(sc["best"][0]) if sc else "—",
            "Worst": _name((sc["worst"] or sc["best"][-1:])[0]) if sc else "—",
        })
    return pd.DataFrame(out, columns=cols)
