"""tests/conftest.py — keep the test suite out of the production database.

Why this exists (incident 2026-09-26): on the owner's machine DATABASE_URL is a
Windows *system* environment variable pointing at the production Neon Postgres,
and ``trade_store._database_url()`` falls back to ``os.environ["DATABASE_URL"]``
when ``st.secrets`` has none. With no conftest, any locally-run test that
reached ``trade_store`` wrote to production — e.g.
``test_tomorrow_watchlist_threads_horizon_through`` logged a fake ``FAKE1.NS``
@ ₹100 pick into ``verdict_log``, which Tomorrow's Watchlist then showed to
users as a "previous pick".

Every DB access in the repo funnels through ``trade_store._get_conn()`` →
``_is_pg()`` → ``_database_url()``, and every real Postgres connection is
ultimately opened by ``psycopg2.connect``. The guard sits at both ends:

1. **Session-wide hard block** — installed when this file is imported, i.e.
   before any test module is collected, and never undone during the session
   (so background threads that outlive their test — test_pages_smoke.py's
   live-price pool — and module-level code are covered, not just test bodies):
   * ``DATABASE_URL`` is removed from ``os.environ``;
   * ``trade_store._database_url`` returns None (ignoring st.secrets too), so
     code takes the SQLite path by default;
   * ``psycopg2.connect`` raises. Tests that exercise the Postgres code path
     against a FAKE pool (tests/test_trade_store_pg_pool.py) still work — a
     fake pool never calls psycopg2.connect — but nothing can open a real
     connection. Note test_pages_smoke.py's socket block does NOT cover this:
     libpq opens its own C-level sockets.
2. **Per-test SQLite isolation** — an autouse fixture points
   ``trade_store._SQLITE_PATH`` at a fresh ``tmp_path`` file and resets the
   pool / schema-ready flags, so tests can't see each other's rows or touch
   the repo's local ``trades.db``.

Opting in to a real Postgres: mark the test ``@pytest.mark.real_postgres``.
It then runs against ``TEST_DATABASE_URL`` (never ``DATABASE_URL``), is
skipped when that isn't set, and fails if it equals the production URL that
was in the environment at startup.
"""
from __future__ import annotations

import hashlib
import os
import threading
import uuid

import pytest

import trade_store

# No test calls NSE's price service (tests/test_data_backups.py re-enables it with a fake).
os.environ["NSE_MCP_DISABLED"] = "1"

# ── Layer 1: session-wide hard block (runs at conftest import) ───────────────

# Keep only a fingerprint of the production URL — enough to refuse a
# TEST_DATABASE_URL that is actually production, without keeping the secret.
def _fingerprint(url: str | None) -> str | None:
    return hashlib.sha256(url.strip().encode()).hexdigest() if url else None


_PROD_URL_FINGERPRINT = _fingerprint(os.environ.pop("DATABASE_URL", None))

_real_database_url = trade_store._database_url
# Set only by the real_postgres opt-in fixture. Deliberately NOT routed through
# the real _database_url(): that reads st.secrets first, which could be prod.
_opt_in_url: str | None = None


def _guarded_database_url():
    return _opt_in_url


trade_store._database_url = _guarded_database_url
trade_store._pg_pool = None

try:
    import psycopg2
except ImportError:  # optional dependency — nothing to block
    psycopg2 = None
else:
    _real_pg_connect = psycopg2.connect

    def _guarded_pg_connect(*args, **kwargs):
        if not _opt_in_url:
            raise RuntimeError(
                "tests/conftest.py: Postgres access is blocked in the test suite. "
                "Mark the test @pytest.mark.real_postgres and set TEST_DATABASE_URL "
                "to a throwaway database to opt in."
            )
        if args and isinstance(args[0], str):
            args = (_direct_endpoint(args[0]),) + args[1:]
        conn = _real_pg_connect(*args, **kwargs)
        _enter_run_schema(conn)
        return conn

    psycopg2.connect = _guarded_pg_connect

# Per-run schema: every CI run shares the Neon `ci-tests` branch, and two runs
# doing DDL / cleanup on the same tables deadlocked (CI run 37014283387). Each
# pytest session now creates its own schema, points every connection's
# search_path at it, and drops it at session end.
_RUN_SCHEMA = f"ci_{os.getpid()}_{uuid.uuid4().hex[:10]}"
_run_schema_created = False
# Concurrent first connects (e.g. the 8-thread real-PG test) would race on
# CREATE SCHEMA IF NOT EXISTS, which raises a unique violation in Postgres.
_run_schema_lock = threading.Lock()


def _direct_endpoint(url: str) -> str:
    # Neon's -pooler endpoint is PgBouncer in transaction mode, where a session
    # SET search_path doesn't stick to the connection — use the direct host.
    return url.replace("-pooler.", ".")


def _enter_run_schema(conn) -> None:
    global _run_schema_created
    cur = conn.cursor()
    with _run_schema_lock:
        if not _run_schema_created:
            cur.execute(f'CREATE SCHEMA IF NOT EXISTS "{_RUN_SCHEMA}"')
            conn.commit()
            _run_schema_created = True
    cur.execute(f'SET search_path TO "{_RUN_SCHEMA}"')
    conn.commit()


def pytest_sessionfinish(session, exitstatus):
    url = os.environ.get("TEST_DATABASE_URL")
    if not (_run_schema_created and url and psycopg2 is not None):
        return
    try:
        conn = _real_pg_connect(_direct_endpoint(url))
        try:
            conn.cursor().execute(f'DROP SCHEMA IF EXISTS "{_RUN_SCHEMA}" CASCADE')
            conn.commit()
        finally:
            conn.close()
    except Exception as e:  # best effort — a leftover schema is harmless
        print(f"conftest: could not drop {_RUN_SCHEMA}: {e}")

# Angel One: a real .streamlit/secrets.toml on the owner's machine made
# "not connected" tests see credentials and page tests attempt live logins.
# Blank the secrets read point session-wide; tests set ANGEL_* env vars or
# stub angel_fetcher functions when they want a configured state.
import data.angel_fetcher as _angel  # noqa: E402

_angel._secrets_section = lambda: {}

# Upstox: same idea; tests set UPSTOX_ANALYTICS_TOKEN when they want it configured.
import data.upstox_fetcher as _upstox  # noqa: E402

_upstox._secrets_section = lambda: {}
os.environ.pop("UPSTOX_ANALYTICS_TOKEN", None)


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "real_postgres: opt in to a real Postgres via TEST_DATABASE_URL "
        "(never DATABASE_URL); skipped when unset",
    )


@pytest.fixture(scope="session", autouse=True)
def _session_sqlite(tmp_path_factory):
    """Default SQLite file for anything running outside a test's own fixture
    scope (leaked background threads, session-scoped fixtures)."""
    trade_store._SQLITE_PATH = str(tmp_path_factory.mktemp("trade_store") / "session.db")
    yield


# ── Layer 2: per-test isolation ──────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _offline_bhavcopy_tier(request, monkeypatch, tmp_path):
    """fetch_single's last tier (NSE bhavcopy) must not hit the network or the
    real data/cache dir in offline tests: point its cache at tmp and make the
    default downloader fail. Tests opt in by patching _default_download."""
    if request.node.get_closest_marker("slow") is not None:
        yield
        return
    import data.nse_bhavcopy_prices as _bp

    def _offline(d):
        raise ConnectionError("bhavcopy download disabled in offline tests")

    monkeypatch.setattr(_bp, "_CACHE_DIR", str(tmp_path / "bhavcopy"))
    monkeypatch.setattr(_bp, "_default_download", _offline)
    monkeypatch.setattr(_bp, "_NEG_CACHE", {})
    yield


@pytest.fixture(autouse=True)
def _isolate_trade_store(request, monkeypatch, tmp_path):
    global _opt_in_url

    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(trade_store, "_SQLITE_PATH", str(tmp_path / "trades.db"))
    monkeypatch.setattr(trade_store, "_pg_pool", None)
    monkeypatch.setattr(trade_store, "_pg_slots", None, raising=False)
    monkeypatch.setattr(trade_store, "_schema_ready_for", None)
    monkeypatch.setattr(trade_store, "_kv_ready_for", None)

    if request.node.get_closest_marker("real_postgres") is None:
        yield
        return

    test_url = os.environ.get("TEST_DATABASE_URL")
    if not test_url:
        pytest.skip("real_postgres test: TEST_DATABASE_URL not set")
    if _PROD_URL_FINGERPRINT and _fingerprint(test_url) == _PROD_URL_FINGERPRINT:
        pytest.fail("TEST_DATABASE_URL is the production DATABASE_URL — refusing to run")

    _opt_in_url = test_url
    try:
        yield
    finally:
        _opt_in_url = None
        pool = trade_store._pg_pool
        if pool is not None:
            pool.closeall()


# ── Offline BSE corp-info (audit 2026-10-07) ─────────────────────────────────

@pytest.fixture(autouse=True)
def _offline_bse_client(request, monkeypatch):
    """`bse` is a real requirement now, so the NSE->BSE corp-info fallback
    runs whenever NSE comes back empty (page smoke, refresh_all_flags...).
    Stub the client constructor -- the one boundary every BSE request goes
    through -- so no non-slow test opens a socket or sleeps in mthrottle.
    Tests that need a client monkeypatch `_get_client` themselves."""
    if request.node.get_closest_marker("slow") is not None:
        yield
        return
    import data.bse_corp_info as _bci
    monkeypatch.setattr(_bci, "_get_client", lambda: None)
    yield


# ── Offline fundamentals auto-fetch ──────────────────────────────────────────

@pytest.fixture(autouse=True)
def _no_auto_filing_fetch(request, monkeypatch):
    """The Auto fundamentals cascade fetches the NSE filing XBRL once a day when
    core fields are missing. Keep that off in offline tests (CI has network);
    tests of the auto-fetch turn it back on with NSE_AUTO_FILING_FETCH=1."""
    if request.node.get_closest_marker("slow") is not None:
        yield
        return
    monkeypatch.setenv("NSE_AUTO_FILING_FETCH", "0")
    yield


# ── Offline India VIX NSE tier ───────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _offline_vix_nse_tier(request, monkeypatch):
    """utils.vix tries NSE allIndices before Yahoo. Keep that tier off the
    network in offline tests (CI has network), so tests that mock only the
    Yahoo payload still exercise Yahoo. tests/test_vix_sources.py patches the
    tiers itself."""
    if request.node.get_closest_marker("slow") is not None:
        yield
        return
    import utils.vix as _vix

    def _offline(timeout=10):
        raise ConnectionError("NSE allIndices disabled in offline tests")

    monkeypatch.setattr(_vix, "_nse_all_indices_payload", _offline)
    yield


# ── Price-store read tier off by default ─────────────────────────────────────

@pytest.fixture(autouse=True)
def _no_price_store_tier(request, monkeypatch):
    """fetch_single's Tier 0.5 (data/price_store.py) reads the daily_bars table
    before Yahoo. Keep it off so fetcher tests see the tiers they mock; tests
    of the store turn it on with NSE_PRICE_STORE=1."""
    if request.node.get_closest_marker("slow") is not None:
        yield
        return
    monkeypatch.setenv("NSE_PRICE_STORE", "0")
    yield


@pytest.fixture(autouse=True)
def _price_store_in_tmp(tmp_path, monkeypatch):
    """The price store is its own SQLite file (data/price_store.db); each test gets a fresh one."""
    monkeypatch.setenv("PRICE_STORE_PATH", str(tmp_path / "price_store.db"))
    yield


@pytest.fixture(autouse=True)
def _clear_snapshot_read_cache():
    """cache._kv_snapshot shares reads for 2 minutes; tests write snapshots and read them back."""
    try:
        from dashboard.shared import cache as _c
        _c._snapshot_reads.clear()
    except Exception:
        pass
    yield


@pytest.fixture(autouse=True)
def _price_clocks_before_open(monkeypatch):
    """data.fetcher flags a frame with no bar from today as "behind" once today's
    session has begun, and upstox_fetcher then asks for today's candles. Both
    clocks read 08:00 IST on the real date, so no test depends on the hour CI
    runs; tests about market hours pin data.fetcher._ist_now / upstox _now_ist."""
    import data.fetcher as _f
    import utils.snapshot_time as _st
    monkeypatch.setattr(_f, "_ist_now",
                        lambda: _st.ist_now().replace(hour=8, minute=0, second=0, microsecond=0))
    monkeypatch.setattr(_upstox, "_now_ist",
                        lambda: _st.ist_now().replace(hour=8, minute=0, second=0, microsecond=0))
    yield
