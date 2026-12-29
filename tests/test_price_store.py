"""Price store (data/price_store.py), its nightly fill (scripts/warm_price_store.py)
and fetch_single's Tier 0.5. All offline: SQLite via conftest, Angel/Yahoo mocked."""
from __future__ import annotations

import datetime
import importlib.util
import os
import sys

import pandas as pd
import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from data import fetcher  # noqa: E402
from data import price_store as ps  # noqa: E402
from utils.nse_holidays import is_trading_day  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "warm_price_store", os.path.join(_ROOT, "scripts", "warm_price_store.py"))
wps = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(wps)


@pytest.fixture(autouse=True)
def _fresh_store(monkeypatch):
    monkeypatch.setattr(ps, "_ready_for", None)
    ps._has_rows_cache.clear()
    fetcher.clear_fetch_cache()
    yield
    ps._has_rows_cache.clear()
    fetcher.clear_fetch_cache()


def _sessions_ending(end: datetime.date, n: int) -> list:
    out, d = [], end
    while len(out) < n:
        if is_trading_day(d):
            out.append(d)
        d -= datetime.timedelta(days=1)
    return sorted(out)


def _frame(dates, start=100.0, step=0.1) -> pd.DataFrame:
    closes = [start + i * step for i in range(len(dates))]
    idx = pd.DatetimeIndex([pd.Timestamp(d) for d in dates], name="Date")
    return pd.DataFrame({"Open": closes, "High": [c + 1 for c in closes],
                         "Low": [c - 1 for c in closes], "Close": closes,
                         "Volume": [1000 + i for i in range(len(dates))]}, index=idx)


def _last_session() -> datetime.date:
    return ps.last_completed_session()


# ── Store round trip ─────────────────────────────────────────────────────────

def test_upsert_load_round_trip_and_status():
    dates = _sessions_ending(_last_session(), 30)
    df = _frame(dates)
    assert ps.upsert_daily_bars("ABC.NS", df, "AngelOne") == 30
    # Re-upsert is an update, not new rows.
    assert ps.upsert_daily_bars("ABC.NS", df, "AngelOne") == 0
    got = ps.load_daily_bars("ABC.NS")
    assert list(got.columns) == ["Open", "High", "Low", "Close", "Volume"]
    assert len(got) == 30
    assert got["Close"].iloc[-1] == pytest.approx(df["Close"].iloc[-1])
    assert got.index[0] == pd.Timestamp(dates[0])
    ps.upsert_daily_bars("XYZ.NS", df.iloc[-5:], "AngelOne")
    st = ps.price_store_status()
    assert st == {"symbols": 2, "latest_date": dates[-1].isoformat(),
                  "oldest_date": dates[0].isoformat(), "rows": 35}


def test_status_and_load_degrade_when_table_missing():
    assert ps.price_store_status() == {"symbols": 0, "latest_date": None,
                                       "oldest_date": None, "rows": 0}
    assert ps.load_daily_bars("ABC.NS", "1y").empty


def test_load_period_filters_start():
    dates = _sessions_ending(_last_session(), 400)
    ps.upsert_daily_bars("ABC.NS", _frame(dates), "AngelOne")
    got = ps.load_daily_bars("ABC.NS", "6mo")
    assert got.index[0].date() >= ps.period_start("6mo")
    assert len(got) < 400


# ── Incremental window ───────────────────────────────────────────────────────

def test_fetch_window_backfill_incremental_and_noop():
    target = datetime.date(2026, 11, 10)
    assert wps.fetch_window(None, target, 2000) == (target - datetime.timedelta(days=2000), target)
    assert wps.fetch_window(datetime.date(2026, 11, 6), target, 2000) == (
        datetime.date(2026, 11, 7), target)
    assert wps.fetch_window(target, target, 2000) is None


def test_last_completed_session_respects_close_and_holidays():
    ist = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
    # Wed 11 Nov 2026 before the close -> Mon 9 Nov (Tue 10 Nov is a holiday);
    # after the close -> Wed.
    assert ps.last_completed_session(datetime.datetime(2026, 11, 11, 11, 0, tzinfo=ist)) == \
        datetime.date(2026, 11, 9)
    assert ps.last_completed_session(datetime.datetime(2026, 11, 11, 18, 30, tzinfo=ist)) == \
        datetime.date(2026, 11, 11)
    # One session behind is fresh, two is not.
    wed_eve = datetime.datetime(2026, 11, 11, 18, 30, tzinfo=ist)
    assert ps.is_fresh(datetime.date(2026, 11, 9), wed_eve) is True
    assert ps.is_fresh(datetime.date(2026, 11, 6), wed_eve) is False
    # Sunday -> Friday.
    assert ps.last_completed_session(datetime.datetime(2026, 11, 8, 12, 0)) == datetime.date(2026, 11, 6)


# ── Nightly job ──────────────────────────────────────────────────────────────

class _FakeClock:
    def __init__(self):
        self.t = 1000.0
        self.sleeps: list = []

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.sleeps.append(s)
        self.t += s


def test_throttle_spaces_calls_at_rps():
    clk = _FakeClock()
    th = wps.Throttle(2.0, clock=clk, sleep=clk.sleep)
    stamps = []
    for _ in range(5):
        th.wait()
        stamps.append(clk.t)
    gaps = [b - a for a, b in zip(stamps, stamps[1:])]
    assert all(g >= 0.5 - 1e-9 for g in gaps)
    assert stamps[-1] - stamps[0] == pytest.approx(2.0)


def test_run_backfills_then_second_run_is_noop(monkeypatch):
    monkeypatch.setenv("ANGEL_BULK_RPS", "2")
    target = _last_session()
    dates = _sessions_ending(target, 50)
    calls = []

    def fake_fetch(sym, d1, d2):
        calls.append((sym, d1, d2))
        return _frame([d for d in dates if d1 <= d <= d2]), "ok"

    clk = _FakeClock()
    r1 = wps.run(["AAA.NS", "BBB.NS"], fetch=fake_fetch, clock=clk, sleep=clk.sleep)
    assert (r1["ok"], r1["skipped"], r1["new_rows"]) == (2, 0, 100)
    assert calls[0][1] == target - datetime.timedelta(days=2000)
    assert r1["line"].startswith("price_store: 2 ok, 0 skipped, 100 new rows, took ")
    # Throttle: second call waited for its 0.5 s slot.
    assert clk.sleeps and clk.sleeps[0] == pytest.approx(0.5)

    r2 = wps.run(["AAA.NS", "BBB.NS"], fetch=fake_fetch, clock=clk, sleep=clk.sleep)
    assert len(calls) == 2            # no new requests
    assert (r2["ok"], r2["skipped"], r2["new_rows"]) == (2, 0, 0)


def test_run_incremental_requests_from_last_date_plus_one():
    target = _last_session()
    dates = _sessions_ending(target, 20)
    ps.upsert_daily_bars("AAA.NS", _frame(dates[:-3]), "AngelOne")
    calls = []

    def fake_fetch(sym, d1, d2):
        calls.append((d1, d2))
        return _frame(dates[-3:], start=101.7), "ok"

    clk = _FakeClock()
    r = wps.run(["AAA.NS"], fetch=fake_fetch, clock=clk, sleep=clk.sleep)
    assert calls == [(dates[-4] + datetime.timedelta(days=1), target)]
    assert r["new_rows"] == 3


def test_rate_limit_sleeps_retries_once_then_skips():
    seq = {"AAA.NS": ["rate_limited", "rate_limited"], "BBB.NS": ["ok"]}
    dates = _sessions_ending(_last_session(), 10)

    def fake_fetch(sym, d1, d2):
        st = seq[sym].pop(0)
        return (_frame(dates), "ok") if st == "ok" else (None, st)

    clk = _FakeClock()
    r = wps.run(["AAA.NS", "BBB.NS"], fetch=fake_fetch, clock=clk, sleep=clk.sleep)
    assert (r["ok"], r["skipped"]) == (1, 1)
    assert wps.RATE_LIMIT_SLEEP_S in clk.sleeps
    assert seq["AAA.NS"] == []        # exactly one retry


def test_rate_limit_streak_stops_run_and_never_raises():
    def fake_fetch(sym, d1, d2):
        return None, "rate_limited"

    clk = _FakeClock()
    syms = [f"S{i}.NS" for i in range(10)]
    r = wps.run(syms, fetch=fake_fetch, clock=clk, sleep=clk.sleep)
    assert r["skipped"] == 10 and r["ok"] == 0
    assert clk.sleeps.count(wps.RATE_LIMIT_SLEEP_S) == wps.MAX_CONSECUTIVE_RATE_LIMITED


def test_fetch_exception_and_errors_are_skips():
    def fake_fetch(sym, d1, d2):
        if sym == "BAD.NS":
            raise RuntimeError("boom")
        return None, "no_token"

    clk = _FakeClock()
    r = wps.run(["BAD.NS", "NOTOK.NS"], fetch=fake_fetch, clock=clk, sleep=clk.sleep)
    assert (r["ok"], r["skipped"], r["new_rows"]) == (0, 2, 0)


def test_hist_api_key_only_when_switched_on(monkeypatch):
    from data import angel_fetcher as af
    monkeypatch.setenv("ANGEL_API_KEY", "main")
    monkeypatch.setenv("ANGEL_HIST_API_KEY", "hist")
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)      # CI sets it; this is the app path
    monkeypatch.delenv("ANGEL_USE_HIST_KEY", raising=False)
    monkeypatch.setattr(af, "_secrets_section", lambda: {})
    monkeypatch.setattr(af, "_USE_HIST_KEY", [False])
    assert af._get_credentials()["api_key"] == "main"
    af.use_hist_api_key(True)
    assert af._get_credentials()["api_key"] == "hist"


def test_fetch_daily_candles_detects_rate_limit(monkeypatch):
    from data import angel_fetcher as af

    class _Resp:
        status_code = 403
        text = "Access denied because of exceeding access rate"

        def json(self):
            raise ValueError("not json")

    monkeypatch.setattr(af, "_get_session", lambda: {"jwt": "j", "api_key": "k"})
    monkeypatch.setattr(af, "_get_token", lambda s, sess: "123")
    monkeypatch.setattr(af._http, "post", lambda *a, **k: _Resp())
    df, status = af.fetch_daily_candles("ABC.NS", datetime.date(2026, 1, 1), datetime.date(2026, 2, 1))
    assert df is None and status == "rate_limited"


# ── Fetcher Tier 0.5 ─────────────────────────────────────────────────────────

def _yahoo_frame(dates, start=100.0):
    return _frame(dates, start=start)


def _no_angel(monkeypatch, market_open=False):
    """Angel off, and pin the market-hours gate so fetch_single (real clock)
    behaves the same whenever CI runs."""
    from data import angel_fetcher as af
    monkeypatch.setattr(af, "is_configured", lambda: False)
    monkeypatch.setattr(ps, "market_open", lambda now=None: market_open)


def test_fetcher_serves_fresh_store(monkeypatch):
    monkeypatch.setenv("NSE_PRICE_STORE", "1")
    _no_angel(monkeypatch)
    dates = _sessions_ending(_last_session(), 300)
    ps.upsert_daily_bars("ABC.NS", _frame(dates), "AngelOne")

    def _boom(*a, **k):
        raise AssertionError("Yahoo must not be called when the store is fresh")

    monkeypatch.setattr(fetcher, "_fetch_yahoo_direct", _boom)
    df = fetcher.fetch_single("ABC.NS", period="1y", interval="1d")
    assert not df.empty
    assert df.index[-1].date() == dates[-1]
    assert df.index[0].date() >= ps.period_start("1y")
    assert fetcher.get_last_diagnostic("PriceStore")["ok"] is True


@pytest.mark.parametrize("case", ["stale", "one_behind", "short"])
def test_fetcher_falls_through_when_stale_or_short(monkeypatch, case):
    monkeypatch.setenv("NSE_PRICE_STORE", "1")
    _no_angel(monkeypatch)
    last = _last_session()
    if case == "stale":
        dates = _sessions_ending(last - datetime.timedelta(days=10), 300)
    elif case == "one_behind":                      # last session not filled yet
        dates = _sessions_ending(last - datetime.timedelta(days=1), 300)
    else:
        dates = _sessions_ending(last, 40)          # 1y requested, ~2 months stored
    ps.upsert_daily_bars("ABC.NS", _frame(dates), "AngelOne")
    ydates = _sessions_ending(last, 250)
    hits = []

    def _yahoo(t, period="1y", interval="1d"):
        hits.append(t)
        return _yahoo_frame(ydates)

    monkeypatch.setattr(fetcher, "_fetch_yahoo_direct", _yahoo)
    df = fetcher.fetch_single("ABC.NS", period="1y", interval="1d")
    assert hits == ["ABC.NS"]
    assert df.index[-1].date() == ydates[-1]
    assert fetcher.get_last_diagnostic("PriceStore")["ok"] is False


# ── Market-hours gate ────────────────────────────────────────────────────────

_IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))


def _store_ending_mon_9_nov():
    ps.upsert_daily_bars("ABC.NS", _frame(_sessions_ending(datetime.date(2026, 11, 9), 300)), "AngelOne")


def test_gate_market_open_never_serves(monkeypatch):
    monkeypatch.setenv("NSE_PRICE_STORE", "1")
    _store_ending_mon_9_nov()
    # Wed 11 Nov 2026 12:00 / 09:15 IST: market open -> Yahoo, although the
    # store holds every completed session (Mon 9; Tue 10 is a holiday).
    for now in (datetime.datetime(2026, 11, 11, 12, 0, tzinfo=_IST),
                datetime.datetime(2026, 11, 11, 9, 15, tzinfo=_IST)):
        assert ps.market_open(now) is True
        assert ps.serve("ABC.NS", "1y", now=now) is None


def test_gate_market_closed_serves_when_current(monkeypatch):
    monkeypatch.setenv("NSE_PRICE_STORE", "1")
    _store_ending_mon_9_nov()
    # Mon 9 Nov 18:45 (after the fill) and Tue 10 Nov (Diwali holiday): closed, current.
    for now in (datetime.datetime(2026, 11, 9, 18, 45, tzinfo=_IST),
                datetime.datetime(2026, 11, 10, 12, 0, tzinfo=_IST),
                datetime.datetime(2026, 11, 11, 8, 0, tzinfo=_IST)):       # pre-open Wed
        assert ps.market_open(now) is False
        df = ps.serve("ABC.NS", "1y", now=now)
        assert df is not None and df.index[-1].date() == datetime.date(2026, 11, 9)
    # Wed 11 Nov 16:00: closed, but Wed's bar isn't in the store yet -> Yahoo.
    assert ps.serve("ABC.NS", "1y", now=datetime.datetime(2026, 11, 11, 16, 0, tzinfo=_IST)) is None


def test_fetcher_uses_yahoo_while_market_open(monkeypatch):
    monkeypatch.setenv("NSE_PRICE_STORE", "1")
    _no_angel(monkeypatch, market_open=True)
    dates = _sessions_ending(_last_session(), 300)
    ps.upsert_daily_bars("ABC.NS", _frame(dates), "AngelOne")
    hits = []

    def _yahoo(t, period="1y", interval="1d"):
        hits.append(t)
        return _yahoo_frame(dates)

    monkeypatch.setattr(fetcher, "_fetch_yahoo_direct", _yahoo)
    fetcher.fetch_single("ABC.NS", period="1y", interval="1d")
    assert hits == ["ABC.NS"]


def test_default_bulk_rps_is_1_4(monkeypatch):
    monkeypatch.delenv("ANGEL_BULK_RPS", raising=False)
    assert wps.DEFAULT_RPS == 1.4
    assert wps._env_float("ANGEL_BULK_RPS", wps.DEFAULT_RPS) == 1.4
    monkeypatch.setenv("ANGEL_BULK_RPS", "2")
    assert wps._env_float("ANGEL_BULK_RPS", wps.DEFAULT_RPS) == 2.0


def test_fetcher_tier_disabled_by_env(monkeypatch):
    monkeypatch.setenv("NSE_PRICE_STORE", "0")
    _no_angel(monkeypatch)
    dates = _sessions_ending(_last_session(), 300)
    ps.upsert_daily_bars("ABC.NS", _frame(dates), "AngelOne")
    hits = []

    def _yahoo(t, period="1y", interval="1d"):
        hits.append(t)
        return _yahoo_frame(dates)

    monkeypatch.setattr(fetcher, "_fetch_yahoo_direct", _yahoo)
    fetcher.fetch_single("ABC.NS", period="1y", interval="1d")
    assert hits == ["ABC.NS"]
    assert ps.serve("ABC.NS", "1y") is None


# ── Split guards ─────────────────────────────────────────────────────────────

def test_split_check_drops_symbol_on_mismatch():
    dates = _sessions_ending(_last_session(), 60)
    ps.upsert_daily_bars("ABC.NS", _frame(dates, start=1000.0), "AngelOne")   # unadjusted
    yahoo = _frame(dates, start=500.0)                                         # 1:2 split-adjusted
    assert ps.price_store_split_check("ABC.NS", yahoo) is True
    assert ps.load_daily_bars("ABC.NS").empty


def test_split_check_keeps_matching_symbol():
    dates = _sessions_ending(_last_session(), 60)
    ps.upsert_daily_bars("ABC.NS", _frame(dates), "AngelOne")
    assert ps.price_store_split_check("ABC.NS", _frame(dates, start=100.5)) is False
    assert len(ps.load_daily_bars("ABC.NS")) == 60


def test_fetcher_runs_split_check_on_yahoo_fallthrough(monkeypatch):
    monkeypatch.setenv("NSE_PRICE_STORE", "1")
    _no_angel(monkeypatch)
    last = _last_session()
    dates = _sessions_ending(last - datetime.timedelta(days=10), 60)          # stale -> Yahoo
    ps.upsert_daily_bars("ABC.NS", _frame(dates, start=1000.0), "AngelOne")
    monkeypatch.setattr(fetcher, "_fetch_yahoo_direct",
                        lambda t, period="1y", interval="1d": _frame(_sessions_ending(last, 80), start=500.0))
    fetcher.fetch_single("ABC.NS", period="6mo", interval="1d")
    assert ps.load_daily_bars("ABC.NS").empty


def test_trim_discontinuity_keeps_post_split_basis():
    dates = _sessions_ending(_last_session(), 40)
    df = _frame(dates, start=1000.0, step=0.0)
    df.iloc[25:, :4] = df.iloc[25:, :4] / 2                                   # 1:2 split on day 25
    ps.upsert_daily_bars("ABC.NS", df, "AngelOne")
    assert ps.trim_discontinuity("ABC.NS") == 25
    left = ps.load_daily_bars("ABC.NS")
    assert len(left) == 15 and left.index[0].date() == dates[25]
    # Indices are exempt (VIX moves >30% for real).
    vix = _frame(dates, start=12.0, step=0.0)
    vix.iloc[30:, :4] = 18.0
    ps.upsert_daily_bars("^INDIAVIX", vix, "AngelOne")
    assert ps.trim_discontinuity("^INDIAVIX") == 0


def test_caption_text():
    from dashboard.shared.cache import price_source_caption
    assert price_source_caption({}) == "Prices: Yahoo (store empty)"
    assert price_source_caption({}, upstox=True) == "Prices: Upstox live feed · Yahoo as backup"
    assert price_source_caption({"rows": 10, "symbols": 2, "latest_date": "2026-11-09"}) == \
        "Prices: store (as of 2026-11-09, 2 names) · Yahoo fallback"


@pytest.mark.real_postgres
def test_store_stays_in_its_own_file_even_with_postgres_configured():
    """Runs only in CI's real-postgres job (TEST_DATABASE_URL). trade_store points at a real
    Postgres there; the price store must still use its own SQLite file (19 Nov 2026)."""
    import trade_store
    assert trade_store._is_pg()
    assert ps._ts()._is_pg() is False
    dates = _sessions_ending(_last_session(), 30)
    df = _frame(dates)
    assert ps.upsert_daily_bars("PGT.NS", df, "AngelOne") == 30
    assert ps.upsert_daily_bars("PGT.NS", df, "AngelOne") == 0
    got = ps.load_daily_bars("PGT.NS", "1y")
    assert len(got) == 30 and got.index[-1].date() == dates[-1]
    assert ps.price_store_status()["rows"] >= 30
    assert ps.all_latest_dates()["PGT.NS"] == dates[-1]
    assert ps.delete_symbol("PGT.NS") == 30


def test_rate_limit_slows_the_pace():
    clk = _FakeClock()
    th = wps.Throttle(1.4, clock=clk, sleep=clk.sleep)
    assert th.slow_down() == pytest.approx(1.4 / wps.SLOW_DOWN_FACTOR)
    for _ in range(20):
        th.slow_down()
    assert 1.0 / th.interval == pytest.approx(wps.MIN_RPS)       # never slower than the floor


def test_time_budget_stops_cleanly_with_a_summary(monkeypatch):
    """16 Nov: the first live run was killed by the workflow limit with no summary line."""
    monkeypatch.setenv("PRICE_STORE_BUDGET_S", "100")
    dates = _sessions_ending(_last_session(), 10)
    clk = _FakeClock()

    def slow_fetch(sym, d1, d2):
        clk.t += 60
        return _frame(dates), "ok"

    syms = [f"S{i}.NS" for i in range(5)]
    r = wps.run(syms, fetch=slow_fetch, clock=clk, sleep=clk.sleep)
    assert (r["ok"], r["skipped"]) == (2, 3)
    assert "stopped at the 2-min budget, 3 left for the next run" in r["line"]
    monkeypatch.setenv("PRICE_STORE_BUDGET_S", "100000")
    r2 = wps.run(syms, fetch=slow_fetch, clock=clk, sleep=clk.sleep)   # carries on where it stopped
    assert (r2["ok"], r2["skipped"]) == (5, 0)


def test_summary_counts_rate_limits():
    seq = ["rate_limited", "ok"]
    dates = _sessions_ending(_last_session(), 10)

    def fake_fetch(sym, d1, d2):
        st = seq.pop(0)
        return (_frame(dates), "ok") if st == "ok" else (None, st)

    clk = _FakeClock()
    r = wps.run(["AAA.NS"], fetch=fake_fetch, clock=clk, sleep=clk.sleep)
    assert r["ok"] == 1 and r["line"].endswith("· 1 rate limits")


# ── Own file, not the shared database (19 Nov 2026: Neon's free transfer ran out) ─────

def test_store_lives_in_its_own_file_not_in_trade_store(monkeypatch, tmp_path):
    """Every overnight scan read ~826 symbols x 2 years of daily bars from Postgres, the
    main user of Neon's 5 GB monthly transfer. The store is now a local SQLite file
    (PRICE_STORE_PATH) that the jobs keep in the Actions cache; trade_store is never used."""
    import trade_store
    path = tmp_path / "ps" / "price_store.db"
    monkeypatch.setenv("PRICE_STORE_PATH", str(path))

    def boom(*a, **k):
        raise AssertionError("price store must not touch trade_store's database")
    monkeypatch.setattr(trade_store, "_get_conn", boom)
    dates = _sessions_ending(_last_session(), 5)
    assert ps.upsert_daily_bars("XYZ.NS", _frame(dates), "AngelOne") == 5
    assert len(ps.load_daily_bars("XYZ.NS")) == 5
    assert path.exists()


def test_scan_jobs_restore_the_price_store_and_the_fill_job_saves_it():
    wf = lambda n: open(f".github/workflows/{n}.yml", encoding="utf-8").read()  # noqa: E731
    fill = wf("warm_price_store")
    assert "PRICE_STORE_PATH: data/price_store.db" in fill
    assert "actions/cache/restore@" in fill and "actions/cache/save@" in fill
    for n in ("warm-top-picks", "warm-preopen-scan", "warm_tomorrow_watchlist", "movers-evidence"):
        src = wf(n)
        assert "PRICE_STORE_PATH: data/price_store.db" in src, n
        assert "price-store-" in src, n


def test_serve_reads_only_from_period_start(monkeypatch):
    monkeypatch.setenv("NSE_PRICE_STORE", "1")
    _store_ending_mon_9_nov()
    now = datetime.datetime(2026, 11, 9, 18, 45, tzinfo=_IST)
    full = ps.load_daily_bars("ABC.NS", None)
    calls = []
    real = ps.load_daily_bars

    def spy(symbol, period=None, start=None):
        calls.append(start)
        return real(symbol, period, start=start)

    monkeypatch.setattr(ps, "load_daily_bars", spy)
    df = ps.serve("ABC.NS", "1y", now=now)
    start = ps.period_start("1y", now.date())
    assert calls == [start - datetime.timedelta(days=7)]
    assert df.equals(full[full.index >= pd.Timestamp(start)])
