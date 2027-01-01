"""
trade_store.py — Storage backend for paper trades and user settings.

Two backends, chosen automatically:
  • SQLite (default)  — local file `trades.db`. Works out of the box, but
    Streamlit Cloud's disk is EPHEMERAL — trades reset on every redeploy.
  • Postgres (opt-in) — set DATABASE_URL and trades survive redeploys.
    Use a free Neon (neon.tech) or Supabase (supabase.com) instance.
    See dashboard/DB_SETUP.md for the 5-minute setup.

Fixes applied vs previous version:
  - _database_url() deliberately NOT cached — tests swap DATABASE_URL between runs
  - _schema_ready / _kv_ready flags — ensure_schema() no longer opens a second
    connection on every read (was opening 2 connections per operation)
  - Postgres connection pool (ThreadedConnectionPool, max 5) — replaces one new
    connection per call which exhausts Neon/Supabase free tier under load
  - user_id column added to user_kv — all users were sharing the same KV namespace,
    overwriting each other's watchlists and settings
  - rename_account / delete_account now call ensure_schema() (were skipping it)
  - fetch_open no-account path now uses _q() consistently
  - edit_trade cursor assigned to variable (was anonymous — risk of GC before commit)
  - open_trade now accepts strategy and action params (were hardcoded "Manual"/"BUY")
  - open_trade validates price > 0, qty > 0, sl < price
  - _get_conn() context manager centralises connection acquire/release
  - _get_conn() waits for a free pool slot instead of raising PoolError when
    scan threads outnumber pool connections (2026-09-27)
"""

from __future__ import annotations

import datetime
import json
import logging
import os
import threading
from contextlib import contextmanager
from typing import Any, List, Optional

import pandas as pd

_log = logging.getLogger("trade_store")
_SQLITE_PATH = "trades.db"

# ── Schema-ready flags — track which DB path the schema was created for ───────
# Storing the path (not just a bool) means tests that swap _SQLITE_PATH to a
# temp file correctly trigger a re-run of the DDL for that new path.
_schema_ready_for: Optional[str] = None
_kv_ready_for:     Optional[str] = None

# ── Postgres connection pool (created once, reused across calls) ──────────────
# psycopg2's ThreadedConnectionPool raises PoolError the moment all maxconn
# connections are out — it never waits. Universe scans run 10+ worker threads
# (ThreadPoolExecutor in dashboard/shared/cache.py) that each read delivery /
# F&O history, so a bare pool failed most tickers and silently dropped the
# delivery sub-score on scan pages. _pg_slots (a semaphore sized to maxconn)
# makes callers queue for a free connection instead.
_PG_MAXCONN = 5
_PG_ACQUIRE_TIMEOUT_S = 30.0
_pg_pool = None
_pg_slots: Optional[threading.BoundedSemaphore] = None
_pg_pool_lock = threading.Lock()
_pg_held = threading.local()   # per-thread count of connections checked out

# ── Postgres outage fallback (19 Nov 2026: Neon's free transfer allowance ran out) ──
# The GitHub jobs set STORE_FALLBACK_PATH. If Postgres then refuses (connect or the
# first query), the process switches to that SQLite file for the rest of the run; the
# workflows cache it between runs and upload it, so the day's snapshots, calls and
# ledger rows can be merged into the database later. The app sets no path and behaves
# as before (reads return their default, writes report failure).
_pg_fallback: Optional[str] = None
_fallback_lock = threading.Lock()


def fallback_reason() -> Optional[str]:
    """Why this process writes to the SQLite fallback file, or None."""
    return _pg_fallback


def _activate_fallback(err: BaseException) -> bool:
    global _pg_fallback, _SQLITE_PATH
    path = os.environ.get("STORE_FALLBACK_PATH")
    if not path:
        return False
    with _fallback_lock:
        if _pg_fallback is None:
            d = os.path.dirname(path)
            if d:
                os.makedirs(d, exist_ok=True)
            _SQLITE_PATH = path
            _pg_fallback = f"{type(err).__name__}: {err}"[:300]
            msg = (f"STORE FALLBACK: Postgres unavailable ({_pg_fallback}); this run reads and "
                   f"writes {path} instead")
            _log.error(msg)
            print(msg, flush=True)
    return True


# ─────────────────────────────────────────────────────────────────────────────
# Backend selection
# ─────────────────────────────────────────────────────────────────────────────

def _database_url() -> Optional[str]:
    """
    Return Postgres URL from Streamlit secrets or env, else None.
    Not cached with lru_cache — tests monkeypatch DATABASE_URL between runs
    and need live re-reads. Fast enough: called only at connection time.
    """
    if _pg_fallback:
        return None
    url = None
    try:
        import streamlit as st
        secrets = getattr(st, "secrets", None)
        if secrets is not None:
            try:
                url = secrets["database"]["url"]
            except Exception as e:
                url = None
                _log.debug("trade_store._database_url: secrets['database']['url'] unavailable: %s", e)
            if not url:
                try:
                    url = secrets["DATABASE_URL"]
                except Exception as e:
                    url = None
                    _log.debug("trade_store._database_url: secrets['DATABASE_URL'] unavailable: %s", e)
    except Exception as e:
        url = None
        _log.debug("trade_store._database_url: st.secrets access failed: %s", e)
    return (url or os.environ.get("DATABASE_URL")) or None


def backend_name() -> str:
    return "postgres" if _database_url() else "sqlite"


def _is_pg() -> bool:
    return bool(_database_url())


def _get_pg_pool():
    """Return (and lazily create) a threaded Postgres connection pool."""
    global _pg_pool, _pg_slots
    if _pg_pool is None:
        with _pg_pool_lock:   # scan threads race here on first use
            if _pg_pool is None:
                from psycopg2 import pool as pg_pool_mod
                pool = pg_pool_mod.ThreadedConnectionPool(1, _PG_MAXCONN, _database_url())
                # Probe once: a project over its quota may accept the connection but
                # refuse queries.
                conn = pool.getconn()
                try:
                    conn.cursor().execute("SELECT 1")   # putconn rolls the transaction back
                except BaseException:
                    closeall = getattr(pool, "closeall", None)
                    if closeall:
                        closeall()
                    raise
                pool.putconn(conn)
                _pg_slots = threading.BoundedSemaphore(_PG_MAXCONN)
                _pg_pool = pool
    return _pg_pool


@contextmanager
def _get_conn():
    """
    Context manager that yields a DB connection and releases it on exit.
    For Postgres: waits (up to _PG_ACQUIRE_TIMEOUT_S) for a free pool slot,
    borrows a connection and returns it. A nested _get_conn() on a thread that
    already holds one skips the wait — blocking there could deadlock the
    thread against itself — and hits the pool directly, as before.
    For SQLite: opens a file connection and closes it.
    """
    pool = None
    if _is_pg():
        try:
            pool = _get_pg_pool()
        except Exception as e:
            if not _activate_fallback(e):
                raise
    if pool is not None:
        slots = _pg_slots
        depth = getattr(_pg_held, "n", 0)
        gated = depth == 0 and slots is not None
        if gated and not slots.acquire(timeout=_PG_ACQUIRE_TIMEOUT_S):
            from psycopg2.pool import PoolError
            raise PoolError(
                f"no Postgres connection free after {_PG_ACQUIRE_TIMEOUT_S:.0f}s "
                f"(pool max {_PG_MAXCONN})"
            )
        try:
            conn = pool.getconn()
        except BaseException:
            if gated:
                slots.release()
            raise
        _pg_held.n = depth + 1
        try:
            yield conn
        finally:
            _pg_held.n = depth
            try:
                pool.putconn(conn)
            finally:
                if gated:
                    slots.release()
    else:
        import sqlite3
        conn = sqlite3.connect(_SQLITE_PATH)
        try:
            yield conn
        finally:
            conn.close()


def _q(sql: str) -> str:
    """Translate '?' placeholders to '%s' on Postgres; leave as-is on SQLite."""
    return sql.replace("?", "%s") if _is_pg() else sql


# read_sql_df lives in the pure utils.sql module; re-exported here for callers
# that already use ``_store.read_sql_df``.
from utils.sql import read_sql_df  # noqa: E402,F401

_IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))


def _now_ist_iso() -> str:
    """Trade timestamps in IST wall-clock, same naive ISO format as before.
    Streamlit Cloud and Actions run in UTC, so datetime.now() stamped trades
    5h30m behind and dated 00:00-05:30 IST trades to the previous day."""
    return datetime.datetime.now(_IST).replace(tzinfo=None).isoformat()


# ─────────────────────────────────────────────────────────────────────────────
# Startup validation
# ─────────────────────────────────────────────────────────────────────────────

def validate_persistence() -> dict:
    """
    Startup check: is the DB reachable and schema valid?
    Returns a structured status dict. Never raises.
    """
    backend   = backend_name()
    ephemeral = (backend == "sqlite")
    status    = {
        "backend":       backend,
        "db_url_present": bool(_database_url()),
        "reachable":     False,
        "schema_ok":     False,
        "ephemeral":     ephemeral,
        "warnings":      [],
        "error":         None,
    }
    if ephemeral:
        status["warnings"].append(
            "SQLite backend: storage is EPHEMERAL on Streamlit Cloud — paper trades, "
            "watchlist and saved settings RESET on every redeploy. Set DATABASE_URL "
            "(Postgres) to persist them. See docs/DEPLOYMENT_CHECKLIST.md."
        )
    try:
        ensure_schema()
        _kv_ensure()
        with _get_conn() as conn:
            cur = conn.cursor()
            cur.execute("SELECT 1 FROM trades LIMIT 1")
            cur.execute("SELECT 1 FROM user_kv LIMIT 1")
        status["reachable"] = True
        status["schema_ok"] = True
    except Exception as e:
        status["error"] = f"{type(e).__name__}: {e}"
        status["warnings"].append(
            f"Database not reachable / schema invalid ({backend}): {e}. "
            "Reads will return empty and writes will fail."
        )
        _log.error("validate_persistence failed (%s): %s", backend, e)
    return status


# ─────────────────────────────────────────────────────────────────────────────
# Schema
# ─────────────────────────────────────────────────────────────────────────────

def ensure_schema() -> None:
    """Create the trades table if needed. Skips if already run for this DB path."""
    global _schema_ready_for
    db_key = _database_url() or _SQLITE_PATH
    if _schema_ready_for == db_key:
        return

    with _get_conn() as conn:
        cur = conn.cursor()
        if _is_pg():
            cur.execute("""
                CREATE TABLE IF NOT EXISTS trades (
                    id          SERIAL PRIMARY KEY,
                    account     TEXT    NOT NULL DEFAULT 'My Account',
                    ticker      TEXT    NOT NULL,
                    strategy    TEXT    NOT NULL DEFAULT 'Manual',
                    action      TEXT    NOT NULL DEFAULT 'BUY',
                    price       DOUBLE PRECISION NOT NULL,
                    quantity    INTEGER NOT NULL,
                    sl          DOUBLE PRECISION,
                    tp          DOUBLE PRECISION,
                    trail_stop  DOUBLE PRECISION,
                    capital     DOUBLE PRECISION,
                    reason      TEXT,
                    timestamp   TEXT    NOT NULL,
                    status      TEXT    DEFAULT 'OPEN',
                    exit_price  DOUBLE PRECISION,
                    exit_reason TEXT,
                    exit_time   TEXT,
                    pnl         DOUBLE PRECISION,
                    pnl_pct     DOUBLE PRECISION
                )
            """)
        else:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS trades (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    account     TEXT    NOT NULL DEFAULT 'My Account',
                    ticker      TEXT    NOT NULL,
                    strategy    TEXT    NOT NULL DEFAULT 'Manual',
                    action      TEXT    NOT NULL DEFAULT 'BUY',
                    price       REAL    NOT NULL,
                    quantity    INTEGER NOT NULL,
                    sl          REAL,
                    tp          REAL,
                    trail_stop  REAL,
                    capital     REAL,
                    reason      TEXT,
                    timestamp   TEXT    NOT NULL,
                    status      TEXT    DEFAULT 'OPEN',
                    exit_price  REAL,
                    exit_reason TEXT,
                    exit_time   TEXT,
                    pnl         REAL,
                    pnl_pct     REAL
                )
            """)
            # Migration: older DBs may lack account column
            cols = [r[1] for r in cur.execute("PRAGMA table_info(trades)").fetchall()]
            if "account" not in cols:
                cur.execute(
                    "ALTER TABLE trades ADD COLUMN account TEXT NOT NULL DEFAULT 'My Account'"
                )
        conn.commit()

    _schema_ready_for = db_key


# ─────────────────────────────────────────────────────────────────────────────
# Accounts
# ─────────────────────────────────────────────────────────────────────────────

def list_accounts() -> List[str]:
    ensure_schema()
    with _get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT DISTINCT account FROM trades ORDER BY account")
        names = [r[0] for r in cur.fetchall() if r[0]]
    return names if names else ["My Account"]


def rename_account(old_name: str, new_name: str) -> None:
    ensure_schema()   # was missing — would crash on a fresh DB
    with _get_conn() as conn:
        cur = conn.cursor()
        cur.execute(_q("UPDATE trades SET account=? WHERE account=?"), (new_name, old_name))
        conn.commit()


def delete_account(name: str) -> None:
    ensure_schema()   # was missing — would crash on a fresh DB
    with _get_conn() as conn:
        cur = conn.cursor()
        cur.execute(_q("DELETE FROM trades WHERE account=?"), (name,))
        conn.commit()


# ─────────────────────────────────────────────────────────────────────────────
# Trades
# ─────────────────────────────────────────────────────────────────────────────

MAX_BUY_STOP_PCT = 10.0  # owner, 1 Jan 2027 (was 8% from 21 Dec): a hand paper BUY never risks more than this


def cap_buy_stop(price, sl):
    """Raise a BUY stop that sits more than MAX_BUY_STOP_PCT below the entry up to that line."""
    if not sl or not price:
        return sl
    return max(float(sl), round(float(price) * (1 - MAX_BUY_STOP_PCT / 100), 2))


def open_trade(
    ticker:   str,
    price:    float,
    qty:      int,
    sl:       float,
    tp:       float,
    reason:   str = "",
    account:  str = "My Account",
    strategy: str = "Manual",       # was hardcoded — now a param
    action:   str = "BUY",          # was hardcoded — now accepts SELL/SHORT too
    timestamp: Optional[str] = None,  # when it filled (IST ISO); defaults to now
) -> int:
    """
    Record a new paper trade. Returns the new trade ID.
    Raises ValueError on invalid inputs (price=0, qty=0, sl above entry).
    """
    if price <= 0:
        raise ValueError(f"Invalid entry price: {price}")
    if qty <= 0:
        raise ValueError(f"Invalid quantity: {qty}")
    if sl is not None and sl < 0:
        raise ValueError(f"Invalid stop loss: {sl}")
    if sl and action.upper() == "BUY" and sl >= price:
        raise ValueError(f"Stop loss ({sl}) must be below entry price ({price}) for a BUY trade")
    if sl and action.upper() in ("SELL", "SHORT") and sl <= price:
        raise ValueError(f"Stop loss ({sl}) must be above entry price ({price}) for a {action.upper()} trade")

    ensure_schema()
    now  = timestamp or _now_ist_iso()
    cols = "account,ticker,strategy,action,price,quantity,sl,tp,capital,reason,timestamp"
    vals = (account, ticker, strategy, action.upper(), price, qty, sl, tp, price * qty, reason, now)

    with _get_conn() as conn:
        cur = conn.cursor()
        if _is_pg():
            cur.execute(_q(f"INSERT INTO trades ({cols}) VALUES (?,?,?,?,?,?,?,?,?,?,?) RETURNING id"), vals)
            new_id = cur.fetchone()[0]
        else:
            cur.execute(f"INSERT INTO trades ({cols}) VALUES (?,?,?,?,?,?,?,?,?,?,?)", vals)
            new_id = cur.lastrowid
        conn.commit()

    return int(new_id)


def close_trade(trade_id: int, exit_price: float, reason: str = "Manual close",
                exit_time: Optional[str] = None) -> bool:
    """Close an OPEN trade. Returns True if a row was closed.

    exit_time: when the exit actually happened (the daily-bar catch-up passes the
    session it found); defaults to now. Only OPEN rows are touched, so a second
    click or a race with auto-close can't overwrite the first exit.
    """
    now = exit_time or _now_ist_iso()
    exit_price = float(exit_price)
    with _get_conn() as conn:
        cur = conn.cursor()
        cur.execute(_q("SELECT price, quantity, action FROM trades WHERE id=?"), (trade_id,))
        row = cur.fetchone()
        if not row:
            return False
        entry_price, qty, action = float(row[0]), int(row[1]), str(row[2]).upper()
        # P&L direction depends on trade side
        direction = -1 if action in ("SELL", "SHORT") else 1
        pnl       = direction * (exit_price - entry_price) * qty
        pnl_pct   = direction * (exit_price / entry_price - 1) * 100 if entry_price > 0 else 0
        cur.execute(
            _q("UPDATE trades SET status='CLOSED', exit_price=?, exit_time=?, "
               "exit_reason=?, pnl=?, pnl_pct=? WHERE id=? AND status='OPEN'"),
            (exit_price, now, reason, round(pnl, 2), round(pnl_pct, 2), int(trade_id)),
        )
        closed = (cur.rowcount or 0) > 0
        conn.commit()
    return closed


def edit_trade(
    trade_id: int,
    sl:       float = None,
    tp:       float = None,
    reason:   str   = None,
) -> None:
    fields, vals = [], []
    if sl is not None:
        fields.append("sl=?")
        vals.append(sl)
    if tp is not None:
        fields.append("tp=?")
        vals.append(tp)
    if reason is not None:
        fields.append("reason=?")
        vals.append(reason)
    if not fields:
        return
    vals.append(trade_id)
    with _get_conn() as conn:
        cur = conn.cursor()   # assigned to variable — prevents GC before commit
        cur.execute(_q(f"UPDATE trades SET {', '.join(fields)} WHERE id=?"), vals)
        conn.commit()
    if sl is not None or tp is not None:
        # The daily-bar catch-up replays prices only from this moment (a stop raised
        # later must not be "hit" on days before it existed).
        kv_set(levels_key(trade_id), _now_ist_iso())


def rescale_trade(trade_id: int, factor: float, ex_date: str, same_days: int = 5) -> bool:
    """A split / bonus: `factor` new shares per old one from ex_date (YYYY-MM-DD). Quantity goes up and
    entry, stop and target come down by it, so the money in the trade is unchanged. The change and its
    record are one transaction, so two jobs running together can't apply one split twice. True when the
    trade changed; False when closed, or a split within same_days of ex_date is already recorded."""
    ensure_schema()
    _kv_ensure()
    key, day = f"splits_applied:{int(trade_id)}", datetime.datetime.fromisoformat(ex_date).date()
    with _get_conn() as conn:
        cur = conn.cursor()
        if not _is_pg():
            cur.execute("BEGIN IMMEDIATE")
        cur.execute(_q("SELECT price, quantity, sl, tp FROM trades WHERE id=? AND status='OPEN'"
                       + (" FOR UPDATE" if _is_pg() else "")), (int(trade_id),))
        row = cur.fetchone()
        cur.execute(_q("SELECT v FROM user_kv WHERE user_id=? AND k=?"), ("default", key))
        kv = cur.fetchone()
        seen = json.loads(kv[0]) if kv and kv[0] else []
        qty = int(int(row[1]) * factor + 1e-6) if row else 0      # a part share is paid out in cash
        if qty < 1 or any(abs((datetime.datetime.fromisoformat(s).date() - day).days) <= same_days for s in seen):
            conn.rollback()
            return False
        price, sl, tp = (round(float(x) / factor, 4) if x else x for x in (row[0], row[2], row[3]))
        cur.execute(_q("UPDATE trades SET price=?, quantity=?, sl=?, tp=? WHERE id=?"),
                    (price, qty, sl, tp, int(trade_id)))
        cur.execute(_q("DELETE FROM user_kv WHERE user_id=? AND k=?"), ("default", key))
        cur.execute(_q("INSERT INTO user_kv (user_id, k, v) VALUES (?,?,?)"),
                    ("default", key, json.dumps(seen + [ex_date])))
        conn.commit()
    # Older daily bars may still be in old prices: the catch-up replays from now on only.
    kv_set(levels_key(trade_id), _now_ist_iso())
    peak = kv_get(f"paper_peak:{int(trade_id)}")
    if peak:
        kv_set(f"paper_peak:{int(trade_id)}", float(peak) / factor)
    return True


def levels_key(trade_id: int) -> str:
    """kv key holding when a trade's SL / TP were last changed (IST ISO)."""
    return f"levels_set_at:{int(trade_id)}"


def load_by_account(account: str) -> pd.DataFrame:
    ensure_schema()
    try:
        with _get_conn() as conn:
            return read_sql_df(
                _q("SELECT * FROM trades WHERE account=? ORDER BY id DESC"),
                conn, params=(account,),
            )
    except Exception as e:
        _log.warning("load_by_account(%r) failed: %s", account, e)
        return pd.DataFrame()


def fetch_open(account: str = None) -> pd.DataFrame:
    ensure_schema()
    try:
        with _get_conn() as conn:
            if account:
                return read_sql_df(
                    _q("SELECT * FROM trades WHERE status='OPEN' AND account=? ORDER BY timestamp DESC"),
                    conn, params=(account,),
                )
            # No-account path: now uses _q() consistently
            return read_sql_df(
                _q("SELECT * FROM trades WHERE status='OPEN' ORDER BY timestamp DESC"),
                conn,
            )
    except Exception as e:
        _log.warning("fetch_open(account=%r) failed: %s", account, e)
        return pd.DataFrame()


# ─────────────────────────────────────────────────────────────────────────────
# Key-value store — user settings & watchlist
# ─────────────────────────────────────────────────────────────────────────────

def _kv_ensure() -> None:
    """Create user_kv table if needed. Skips if already run for this DB path."""
    global _kv_ready_for
    db_key = _database_url() or _SQLITE_PATH
    if _kv_ready_for == db_key:
        return
    with _get_conn() as conn:
        cur = conn.cursor()
        if _is_pg():
            cur.execute("""
                CREATE TABLE IF NOT EXISTS user_kv (
                    user_id TEXT NOT NULL DEFAULT 'default',
                    k       TEXT NOT NULL,
                    v       TEXT,
                    PRIMARY KEY (user_id, k)
                )
            """)
        else:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS user_kv (
                    user_id TEXT NOT NULL DEFAULT 'default',
                    k       TEXT NOT NULL,
                    v       TEXT,
                    PRIMARY KEY (user_id, k)
                )
            """)
            # Migration: older single-user DBs had (k TEXT PRIMARY KEY) only
            cols = [r[1] for r in cur.execute("PRAGMA table_info(user_kv)").fetchall()]
            if "user_id" not in cols:
                # SQLite can't ALTER PRIMARY KEY — recreate the table
                cur.execute("ALTER TABLE user_kv RENAME TO user_kv_old")
                cur.execute("""
                    CREATE TABLE user_kv (
                        user_id TEXT NOT NULL DEFAULT 'default',
                        k       TEXT NOT NULL,
                        v       TEXT,
                        PRIMARY KEY (user_id, k)
                    )
                """)
                cur.execute(
                    "INSERT INTO user_kv (user_id, k, v) SELECT 'default', k, v FROM user_kv_old"
                )
                cur.execute("DROP TABLE user_kv_old")
        conn.commit()
    _kv_ready_for = db_key


def kv_get(key: str, default: Any = None, user_id: str = "default") -> Any:
    """
    Read a JSON-serialised setting for a specific user.
    Returns `default` if missing or on failure.
    `user_id` defaults to 'default' — pass st.experimental_user.email for
    per-user isolation on Streamlit Cloud with login enabled.
    """
    try:
        return kv_get_strict(key, default, user_id)
    except Exception as e:
        _log.warning("kv_get(%r, user=%r) failed: %s", key, user_id, e)
        return default


def kv_get_strict(key: str, default: Any = None, user_id: str = "default") -> Any:
    """kv_get that raises when the read fails, so `default` always means "nothing saved". Use it
    before writing back a value that was read (a failed read must not look like an empty one)."""
    _kv_ensure()
    with _get_conn() as conn:
        cur = conn.cursor()
        cur.execute(_q("SELECT v FROM user_kv WHERE user_id=? AND k=?"), (user_id, key))
        row = cur.fetchone()
        return json.loads(row[0]) if row and row[0] is not None else default


def lab_kv_get(key: str, default: Any = None, user_id: str = "default") -> Any:
    """Read one setting from the lab app's storage (Postgres schema ``lab`` / ``lab_<file>.db``)
    without switching this process to it. Read-only; ``default`` when missing or on any failure."""
    try:
        if _is_pg():
            with _get_conn() as conn:
                cur = conn.cursor()
                try:
                    cur.execute("SELECT v FROM lab.user_kv WHERE user_id=%s AND k=%s", (user_id, key))
                    row = cur.fetchone()
                finally:
                    conn.rollback()   # leave no open transaction on the pooled connection
        else:
            import sqlite3
            d, name = os.path.split(_SQLITE_PATH)
            path = os.path.abspath(os.path.join(d, name if name.startswith("lab_") else "lab_" + name))
            if not os.path.exists(path):
                return default
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            try:
                row = conn.execute("SELECT v FROM user_kv WHERE user_id=? AND k=?", (user_id, key)).fetchone()
            finally:
                conn.close()
        return json.loads(row[0]) if row and row[0] is not None else default
    except Exception as e:
        _log.debug("lab_kv_get(%r) failed: %s", key, e)
        return default


def lab_trades(strategy: str) -> pd.DataFrame:
    """One lab book's trades from the lab app's storage, without switching this process to it.
    Read-only; an empty frame when the lab has none or on any failure."""
    try:
        if _is_pg():
            with _get_conn() as conn:
                try:
                    return read_sql_df("SELECT * FROM lab.trades WHERE strategy=%s ORDER BY id", conn,
                                       params=(strategy,))
                finally:
                    conn.rollback()   # leave no open transaction on the pooled connection
        import sqlite3
        d, name = os.path.split(_SQLITE_PATH)
        path = os.path.abspath(os.path.join(d, name if name.startswith("lab_") else "lab_" + name))
        if not os.path.exists(path):
            return pd.DataFrame()
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            return read_sql_df("SELECT * FROM trades WHERE strategy=? ORDER BY id", conn, params=(strategy,))
        finally:
            conn.close()
    except Exception as e:
        _log.debug("lab_trades(%r) failed: %s", strategy, e)
        return pd.DataFrame()


def kv_set(key: str, value: Any, user_id: str = "default", compact: bool = False) -> bool:
    """
    Upsert a JSON-serialisable setting for a specific user.
    Returns True on success, False on failure (never silent).
    `user_id` defaults to 'default' — single-user setups work unchanged.
    `compact` drops the spaces after "," and ":" (the price relay rewrites its
    quote document every ~20 s, so fewer bytes means less database transfer).
    """
    try:
        _kv_ensure()
        payload = json.dumps(value, separators=(",", ":")) if compact else json.dumps(value)
        with _get_conn() as conn:
            cur = conn.cursor()
            if _is_pg():
                cur.execute(
                    "INSERT INTO user_kv (user_id, k, v) VALUES (%s, %s, %s) "
                    "ON CONFLICT (user_id, k) DO UPDATE SET v = EXCLUDED.v",
                    (user_id, key, payload),
                )
            else:
                cur.execute(
                    "INSERT OR REPLACE INTO user_kv (user_id, k, v) VALUES (?, ?, ?)",
                    (user_id, key, payload),
                )
            conn.commit()
        return True
    except Exception as e:
        _log.error("kv_set(%r, user=%r) FAILED — setting not persisted: %s", key, user_id, e)
        return False


def kv_keys(prefix: str, user_id: str = "default") -> List[str]:
    """All KV keys for ``user_id`` that start with ``prefix`` (sorted). [] on failure."""
    try:
        _kv_ensure()
        like = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        with _get_conn() as conn:
            cur = conn.cursor()
            cur.execute(_q("SELECT k FROM user_kv WHERE user_id=? AND k LIKE ? ESCAPE '\\' ORDER BY k"),
                        (user_id, like))
            return [r[0] for r in cur.fetchall()]
    except Exception as e:
        _log.warning("kv_keys(%r, user=%r) failed: %s", prefix, user_id, e)
        return []


def kv_delete(key: str, user_id: str = "default") -> bool:
    """Delete a single KV entry. Returns True on success."""
    try:
        _kv_ensure()
        with _get_conn() as conn:
            cur = conn.cursor()
            cur.execute(_q("DELETE FROM user_kv WHERE user_id=? AND k=?"), (user_id, key))
            conn.commit()
        return True
    except Exception as e:
        _log.warning("kv_delete(%r, user=%r) failed: %s", key, user_id, e)
        return False


# Daily score snapshot (G8): one row per (IST date, ticker); the last run of the
# day wins, so the stored row is the one closest to the close.
_DAILY_SCORE_KEYS = ("score", "technical", "momentum", "volume", "sentiment",
                     "action", "price", "vix_regime")


def save_daily_scores(scored: dict, logged_date: Optional[str] = None) -> int:
    """Upsert every scored ticker (ticker -> score dict) into daily_scores.
    Returns rows written. Raises on DB failure; callers decide if that is fatal."""
    day = logged_date or _now_ist_iso()[:10]
    rows = [(day, t, *(s.get(k) for k in _DAILY_SCORE_KEYS)) for t, s in (scored or {}).items()]
    with _get_conn() as conn:
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS daily_scores (
                logged_date TEXT NOT NULL, ticker TEXT NOT NULL,
                score REAL, technical REAL, momentum REAL, volume REAL, sentiment REAL,
                action TEXT, close_price REAL, regime TEXT,
                PRIMARY KEY (logged_date, ticker)
            )
        """)
        cur.executemany(_q(
            "INSERT INTO daily_scores (logged_date, ticker, score, technical, momentum, volume, "
            "sentiment, action, close_price, regime) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (logged_date, ticker) DO UPDATE SET score = EXCLUDED.score, "
            "technical = EXCLUDED.technical, momentum = EXCLUDED.momentum, "
            "volume = EXCLUDED.volume, sentiment = EXCLUDED.sentiment, action = EXCLUDED.action, "
            "close_price = EXCLUDED.close_price, regime = EXCLUDED.regime"), rows)
        conn.commit()
    return len(rows)



# Snapshot generated_at helpers — live in utils/snapshot_time.py (pure, so
# callers that stub trade_store in tests can still use them); re-exported here
# because every snapshot reader/writer already imports trade_store.
from utils.snapshot_time import (  # noqa: E402,F401
    parse_snapshot_timestamp,
    snapshot_age_seconds,
    snapshot_timestamp,
)
