"""Movers radar + holding guard: pure selection / evidence maths, NSE feed parsing, alert wiring."""
from __future__ import annotations

import datetime as dt

import numpy as np
import pandas as pd
import pytest

from analysis import movers as M

BANDS = {"RELIANCE": "Large", "PERSISTENT": "Mid", "KAYNES": "Small"}
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))


# ── tiers and watchlist ranks ───────────────────────────────────────────────

def test_band_map_and_unknown_symbols_are_micro():
    rows = [{"Symbol": "RELIANCE", "Index": "NIFTY50"}, {"Symbol": "IRFC", "Index": "NEXT50"},
            {"Symbol": "PERSISTENT", "Index": "MIDCAP150"}, {"Symbol": "KAYNES", "Index": "SMALLCAP250"}]
    b = M.band_map(rows)
    assert b == {"RELIANCE": "Large", "IRFC": "Large", "PERSISTENT": "Mid", "KAYNES": "Small"}
    assert M.cap_band("STYLEBAAZA.NS", b) == "Micro"


def test_watchlist_ranks_any_rank_first_bucket_wins():
    data = {"breakout_candidates": [{"ticker": f"X{i}.NS"} for i in range(1, 15)] + [{"ticker": "DHANBANK.NS"}],
            "reversal_watch": [{"ticker": "DHANBANK.NS"}, {"ticker": "PFC.NS"}],
            "breakdown_watch": [{"ticker": "WEAK.NS"}]}
    r = M.watchlist_ranks(data)
    assert r["DHANBANK"] == ("Breakout", 15, 1)
    assert r["PFC"] == ("Reversal", 2, 1)
    assert r["WEAK"][2] == -1
    assert M.watchlist_ranks(None) == {}


# ── selection ───────────────────────────────────────────────────────────────

def _row(sym, pct, price=100.0, turnover_cr=50.0):
    return {"symbol": sym, "pct": pct, "price": price, "turnover_cr": turnover_cr}


def test_thresholds_differ_by_tier():
    rows = [_row("RELIANCE", 3.2), _row("PERSISTENT", 4.0), _row("KAYNES", 7.5), _row("TINY", 7.9)]
    out = M.select_movers(rows, bands=BANDS, ranks={})
    assert [m["symbol"] for m in out] == ["RELIANCE", "KAYNES"]   # mid needs 5%, micro 8%
    assert [m["band"] for m in out] == ["Large", "Small"]


def test_watchlist_names_qualify_early_are_listed_first_and_skip_the_cap():
    ranks = {"DHANBANK": ("Breakout", 14, 1), "WEAK": ("Breakdown risk", 3, -1)}
    rows = [_row(f"M{i}", 9 + i) for i in range(8)] + [_row("DHANBANK", 4.5), _row("WEAK", 9.0)]
    out = M.select_movers(rows, bands={}, ranks=ranks, per_band=5)
    syms = [m["symbol"] for m in out]
    assert syms[0] == "DHANBANK" and out[0]["watchlist"] == ("Breakout", 14, 1)
    assert len(syms) == 5                                   # 1 watchlist + 4 others in the band
    assert "WEAK" not in syms[:1] and out[1]["pct"] >= out[2]["pct"]


def test_filters_repeats_penny_and_illiquid():
    rows = [_row("A", 9, price=5), _row("B", 9, turnover_cr=0.2), _row("C", 9), _row("D", 9)]
    out = M.select_movers(rows, bands={}, ranks={}, already=["D.NS"])
    assert [m["symbol"] for m in out] == ["C"]


def test_restrict_to_lists_keeps_holdings_paper_watchlist_and_large_caps():
    rows = [_row("RELIANCE", 3.4), _row("TINYHELD", 9), _row("PAPERCO", 9), _row("DHANBANK", 6),
            _row("WEAK", 9), _row("STYLEBAAZA", 14)]
    ranks = {"DHANBANK": ("Breakout", 14, 1), "WEAK": ("Breakdown risk", 3, -1)}
    out = M.restrict_to_lists(rows, bands=BANDS, ranks=ranks, held=["TINYHELD.NS"], paper=["PAPERCO"])
    assert [r["symbol"] for r in out] == ["RELIANCE", "TINYHELD", "PAPERCO", "DHANBANK"]
    assert M.restrict_to_lists(rows[-1:], bands=BANDS, ranks={}) == []


# ── evidence table ──────────────────────────────────────────────────────────

def _frame(closes, vols=None):
    idx = pd.bdate_range("2024-01-01", periods=len(closes))
    return pd.DataFrame({"Close": closes, "Volume": vols if vols is not None else [1000.0] * len(closes)},
                        index=idx)


def test_move_events_measures_excess_vs_nifty():
    closes = [100.0] * 40
    closes[30] = 106.0                                      # +6% day
    for i in range(31, 40):
        closes[i] = 106.0
    closes[35] = 110.0                                      # 5 sessions after the move
    vols = [1000.0] * 40
    vols[30] = 4000.0
    stock = _frame(closes, vols)
    nifty = pd.Series(np.linspace(100, 101, 40), index=stock.index)
    ev = M.move_events(stock, nifty, horizon=5)
    assert len(ev) == 1
    row = ev.iloc[0]
    assert row["pct"] == pytest.approx(6.0)
    assert row["vol_ratio"] == pytest.approx(4.0)
    n0, n5 = nifty.iloc[30], nifty.iloc[35]
    assert row["excess"] == pytest.approx((110 / 106 - 1) * 100 - (n5 / n0 - 1) * 100)


def test_table_lookup_falls_back_to_any_volume_and_needs_enough_cases():
    table = {"Mid|1|2": {"n": 10, "median_excess": 3.0, "beat_pct": 70, "horizon": 5},
             "Mid|1|any": {"n": 120, "median_excess": -1.2, "beat_pct": 41, "horizon": 5}}
    hit = M.chase_lookup(table, "Mid", 6.0, vol_ratio=4.0)
    assert hit["key"] == "Mid|1|any"                        # the 3x+ volume bucket has too few cases
    assert "gave some back" in M.evidence_phrase(hit) and "n=120" in M.evidence_phrase(hit)
    assert M.chase_lookup(table, "Large", 6.0) is None
    assert M.evidence_phrase(None).startswith("past record: too few")


def test_build_chase_table_end_to_end():
    rng = np.random.default_rng(0)
    idx = pd.bdate_range("2022-01-03", periods=400)
    nifty = pd.Series(100 * np.cumprod(1 + rng.normal(0, 0.008, 400)), index=idx)
    hist = {}
    for s in ("AAA.NS", "BBB.NS"):
        rets = rng.normal(0, 0.03, 400)
        hist[s] = pd.DataFrame({"Close": 100 * np.cumprod(1 + rets),
                                "Volume": rng.uniform(1e5, 3e5, 400)}, index=idx)
    t = M.build_chase_table(hist, nifty, lambda s: "Small")
    assert t and all(k.startswith("Small|") for k in t)
    assert sum(v["n"] for k, v in t.items() if k.endswith("|any")) > 10


# ── holding guard ───────────────────────────────────────────────────────────

def test_guard_only_real_trouble():
    assert M.guard_reason(-2.5, "Large") is None                     # ordinary day
    assert "down -5.4%" in M.guard_reason(-5.4, "Large")
    assert M.guard_reason(-6.0, "Mid") is None                       # mid caps need -7%
    assert M.guard_reason(1.0, "Large", results_score=-35) == "weak quarterly results"
    assert "auditor resigned" in M.guard_reason(None, "Small", negative_filings=["auditor resigned"])


# ── NSE feed parsing ────────────────────────────────────────────────────────

def test_parse_gainers_prefers_allsec_and_converts_turnover():
    from data.nse_movers import parse_gainers, parse_volume_gainers, snapshot_gainers
    payload = {"NIFTY": {"data": [{"symbol": "RELIANCE", "series": "EQ", "ltp": 1500, "perChange": 3.1}]},
               "allSec": {"data": [
                   {"symbol": "STYLEBAAZA", "series": "EQ", "ltp": 412.5, "prev_price": 360.0,
                    "net_price": 14.58, "turnover": 4321.0},
                   {"symbol": "XBOND", "series": "N1", "ltp": 1000, "perChange": 9},
                   {"symbol": "DHANBANK", "series": "BE", "lastPrice": 42.84, "pChange": 6.46}]}}
    rows = parse_gainers(payload)
    assert [r["symbol"] for r in rows] == ["STYLEBAAZA", "DHANBANK"]
    assert rows[0]["turnover_cr"] == pytest.approx(43.21) and rows[0]["source"] == "NSE"
    assert parse_gainers("garbage") == []
    assert parse_volume_gainers({"data": [{"symbol": "STYLEBAAZA", "week1volChange": 3.4}]}) == {"STYLEBAAZA": 3.4}
    snap = {"data": {"PFC.NS": {"ticker": "PFC.NS", "return_1d": 5.5, "price": 410}}}
    assert snapshot_gainers(snap)[0]["symbol"] == "PFC" and snapshot_gainers(None) == []


def test_fetch_gainers_falls_back_to_scan_when_nse_is_down(monkeypatch):
    import data.nse_movers as NM
    monkeypatch.setattr(NM, "fetch_nse_gainers", lambda: [])
    rows = NM.fetch_gainers({"data": {"PFC.NS": {"return_1d": 5.5, "price": 410}}})
    assert rows[0]["source"] == "scan"


# ── alert wiring ────────────────────────────────────────────────────────────

@pytest.fixture
def wired(monkeypatch):
    import alerts.check_alerts as ca
    import alerts.movers_alerts as ma
    sent = []
    monkeypatch.setattr(ca, "_FORCE_SEND", False)
    monkeypatch.setattr(ca, "dispatch", lambda msg, *, subject="x": sent.append(msg) or True)
    kv = {}
    monkeypatch.setattr(ma, "_kv", lambda key, user="_system": kv.get(key))
    monkeypatch.setattr(ma, "_kv_set", lambda key, value: kv.__setitem__(key, value))
    monkeypatch.setattr(ma, "_fresh", lambda snap, h: snap)
    monkeypatch.setattr(ma, "_bands", lambda: {"RELIANCE": "Large"})
    monkeypatch.setattr(ma, "_events_by_symbol", lambda now, days=3: {})
    monkeypatch.setattr(ma, "_prev_closes", lambda sym, today: [])
    monkeypatch.setattr(ma, "_bad_headlines", lambda sym, now: [])
    monkeypatch.setattr(ma, "guard_upkeep", lambda state, today: None)
    monkeypatch.setattr(ma, "line_breaks", lambda today: {})
    return ma, sent, kv


def test_radar_sends_new_movers_once_and_logs_them(wired, monkeypatch):
    ma, sent, kv = wired
    import data.nse_movers as NM
    monkeypatch.setattr(NM, "fetch_gainers", lambda snap=None: [
        {"symbol": "STYLEBAAZA", "pct": 14.6, "price": 412.5, "turnover_cr": 43, "source": "NSE", "vol_ratio": 3.4},
        {"symbol": "TINYHELD", "pct": 14.6, "price": 80.0, "turnover_cr": 5, "source": "NSE", "vol_ratio": 3.4},
        {"symbol": "PAPERCO", "pct": 8.5, "price": 120.0, "turnover_cr": 5, "source": "NSE"},
        {"symbol": "RELIANCE", "pct": 3.4, "price": 1500, "turnover_cr": 900, "source": "NSE"},
        {"symbol": "DHANBANK", "pct": 6.5, "price": 42.84, "turnover_cr": 20, "source": "NSE"}])
    monkeypatch.setattr(ma, "_holdings", lambda: ["TINYHELD"])
    monkeypatch.setattr(ma, "_paper_symbols", lambda: ["PAPERCO"])
    kv["tomorrow_watchlist_snapshot"] = {"data": {"breakout_candidates": [{"ticker": f"X{i}.NS"} for i in range(13)]
                                                  + [{"ticker": "DHANBANK.NS"}]}}
    kv["all_scored_snapshot"] = {"data": {"RELIANCE.NS": {"score": 74, "action": "BUY", "sl": 1440}}}
    kv["movers_evidence"] = {"table": {"Micro|3|any": {"n": 80, "median_excess": -2.1, "beat_pct": 38, "horizon": 5}}}
    state, now = {}, dt.datetime(2026, 11, 17, 11, 0, tzinfo=IST)
    assert ma.check_movers_radar(state, "2026-11-17", now=now) == 1
    msg = sent[0]
    assert "Movers radar" in msg and "all NSE stocks" in msg
    assert "Large cap" in msg and "Micro / other" in msg
    assert "DHANBANK" in msg and "Tomorrow's Watchlist #14 (Breakout)" in msg
    assert "STYLEBAAZA" not in msg                        # micro cap on none of your lists
    assert "TINYHELD" in msg and "you hold it" in msg
    assert "PAPERCO" in msg and "open paper trade" in msg
    assert "BUY, stop ₹1,440.00" in msg                  # BUY only with score 70+ and a stop
    assert "-2.1 pts vs Nifty" in msg and "3.4x normal volume" in msg
    assert "guarantee" not in msg.lower() and "sure" not in msg.lower()
    assert {r["symbol"] for r in kv["movers_radar:2026-11-17"]} == {"TINYHELD", "PAPERCO", "RELIANCE", "DHANBANK"}
    # same names on the next run: nothing new to send
    assert ma.check_movers_radar(state, "2026-11-17", now=now) == 0 and len(sent) == 1


def test_radar_sends_nothing_when_only_unlisted_small_names_move(wired, monkeypatch):
    """18 Nov 09:45: five micro caps, all 'no action: not on your lists'. Now nothing is sent."""
    ma, sent, kv = wired
    import data.nse_movers as NM
    monkeypatch.setattr(NM, "fetch_gainers", lambda snap=None: [
        {"symbol": f"MICRO{i}", "pct": 12.0 + i, "price": 50.0, "turnover_cr": 5, "source": "NSE"} for i in range(5)])
    monkeypatch.setattr(ma, "_holdings", lambda: [])
    monkeypatch.setattr(ma, "_paper_symbols", lambda: [])
    state = {}
    assert ma.check_movers_radar(state, "2026-11-18", now=dt.datetime(2026, 11, 18, 9, 45, tzinfo=IST)) == 0
    assert sent == [] and not any(k.startswith("movers_msg_") for k in state)


def test_radar_quiet_outside_window_and_at_daily_cap(wired):
    ma, sent, _ = wired
    early = dt.datetime(2026, 11, 17, 9, 20, tzinfo=IST)
    assert ma.check_movers_radar({}, "2026-11-17", now=early) == 0
    capped = {f"movers_msg_{i}": "2026-11-17" for i in range(1, ma.RADAR_MAX_MSGS + 1)}
    assert ma.check_movers_radar(capped, "2026-11-17", now=early.replace(hour=12)) == 0
    assert sent == []


def test_holding_guard_sends_only_trouble_once(wired, monkeypatch):
    ma, sent, kv = wired
    monkeypatch.setattr(ma, "_where_held", lambda: {"RELIANCE": ["Mrinal's Holdings"], "PFC": ["Papa"], "COALINDIA": ["Papa"]})
    quotes = {"RELIANCE": {"price": 1400, "chg_pct": -6.2}, "PFC": {"price": 400, "chg_pct": -1.0},
              "COALINDIA": {"price": 380, "chg_pct": -0.5}}
    import utils.live_price as lp
    monkeypatch.setattr(lp, "get_live_quote", lambda s: quotes.get(s))
    monkeypatch.setattr(ma, "_events_by_symbol", lambda now, days=3: {
        "COALINDIA": [{"category": "Resignation", "headline": "Statutory auditor resigns", "detail": ""}]})
    state, now = {}, dt.datetime(2026, 11, 17, 11, 0, tzinfo=IST)
    assert ma.check_holding_guard(state, "2026-11-17", now=now) == 1
    msg = sent[0]
    assert "RELIANCE" in msg and "COALINDIA" in msg and "PFC" not in msg
    assert ma.check_holding_guard(state, "2026-11-17", now=now) == 0
    assert [e["symbol"] for e in kv[ma.GUARD_LOG_KEY]] == ["RELIANCE", "COALINDIA"]


def test_guard_catches_a_two_day_slide_and_bad_news(wired, monkeypatch):
    """VOGL, Dec 2026: 28.05 -> 26.68 -> 24.97, each day under the one-day level."""
    ma, sent, kv = wired
    monkeypatch.setattr(ma, "_where_held", lambda: {"VOGL": ["Mrinal's Holdings"], "PFC": ["Papa"]})
    import utils.live_price as lp
    monkeypatch.setattr(lp, "get_live_quote", lambda s: {"VOGL": {"price": 24.97, "chg_pct": -6.4},
                                                         "PFC": {"price": 400, "chg_pct": -0.5}}[s])
    monkeypatch.setattr(ma, "_prev_closes", lambda s, t: [27.0, 28.05, 26.68] if s == "VOGL" else [401, 402])
    monkeypatch.setattr(ma, "_bad_headlines", lambda s, n: ["PFC shares slump on probe"] if s == "PFC" else [])
    now = dt.datetime(2026, 12, 21, 11, 0, tzinfo=IST)
    assert ma.check_holding_guard({}, "2026-12-21", now=now) == 1
    assert "down -11.0% over the last 2 sessions" in sent[0] and "news: PFC shares slump" in sent[0]
    assert "in Mrinal's Holdings" in sent[0] and "in Papa" in sent[0]


def test_multi_day_drop_and_grading():
    assert M.multi_day_drop([28.05, 26.68], 24.97) == (-11.0, 2)
    assert M.multi_day_drop([100, 98, 96], 92) is None                # -8% is not a slide
    assert M.multi_day_drop([], 50) is None and M.multi_day_drop([10, 9], None) is None
    closes = pd.Series([25.0, 26.0, 24.0, 23.0, 22.5, 22.0],
                       index=pd.to_datetime(["2026-12-21", "2026-12-22", "2026-12-23", "2026-12-24",
                                             "2026-12-28", "2026-12-29"]))
    avg = {"2026-12-21": 100.0, "2026-12-29": 102.0}
    g = M.grade_guard_hit({"date": "2026-12-21", "price": 25.0}, closes, avg)
    assert g["ret_5"] == pytest.approx(-12.3) and g["avg_5"] == pytest.approx(2.0)
    assert "ret_10" not in g


@pytest.fixture
def kvstore(monkeypatch):
    import trade_store as store
    kv = {}
    monkeypatch.setattr(store, "kv_get", lambda k, d=None, user_id="default": kv.get(k, d))
    monkeypatch.setattr(store, "kv_get_strict", store.kv_get)
    monkeypatch.setattr(store, "kv_set", lambda k, v, user_id="default", compact=False: kv.__setitem__(k, v) or True)
    return kv


def test_portfolio_migration_keeps_papa(kvstore):
    from utils import portfolios as P
    papa = [{"ticker": "ITC.NS", "quantity": 10.0, "avg_buy_price": 400.0, "date_bought": ""}]
    kvstore.update({"portfolios": {"Papa": papa},
                    "manual_portfolio_holdings": [{"ticker": "VOGL.NS", "quantity": 100.0,
                                                   "avg_buy_price": 41.63, "date_bought": ""}]})
    pf = P.load()
    assert pf["Papa"] == papa and pf["Mrinal's Holdings"][0]["ticker"] == "VOGL.NS"
    assert P.where_held(pf) == {"VOGL": ["Mrinal's Holdings"], "ITC": ["Papa"]}
    assert P.save("Papa", papa + [{"ticker": "TCS.NS", "quantity": 1.0, "avg_buy_price": 1.0, "date_bought": ""}])
    assert set(kvstore["portfolios"]) == {"Papa", "Mrinal's Holdings"}      # migrated on first save
    assert len(kvstore["portfolios"]["Papa"]) == 2


def test_broker_sync_mirrors_angel_one_and_never_touches_papa(kvstore, monkeypatch):
    import alerts.movers_alerts as ma
    import data.angel_fetcher as af
    papa = [{"ticker": "VOGL.NS", "quantity": 7.0, "avg_buy_price": 50.0, "date_bought": ""}]
    kvstore["portfolios"] = {"Papa": papa, "Angel One": [
        {"ticker": "ANGELONE.NS", "quantity": 5.0, "avg_buy_price": 2000.0, "date_bought": "2026-01-01"},
        {"ticker": "SOLD.NS", "quantity": 1.0, "avg_buy_price": 10.0, "date_bought": ""}]}
    monkeypatch.setattr(af, "get_holdings", lambda: [{"symbol": "ANGELONE", "qty": 9, "avg_price": 1900.0},
                                                     {"symbol": "VOGL", "qty": 100, "avg_price": 41.63}])
    assert ma.sync_broker_holdings() == ["VOGL"]
    ao = kvstore["portfolios"]["Mrinal's Holdings"]
    assert "Angel One" not in kvstore["portfolios"]
    assert ao == [{"ticker": "ANGELONE.NS", "quantity": 9.0, "avg_buy_price": 1900.0, "date_bought": "2026-01-01"},
                  {"ticker": "VOGL.NS", "quantity": 100.0, "avg_buy_price": 41.63, "date_bought": ""}]
    assert kvstore["portfolios"]["Papa"] == papa and kvstore["manual_portfolio_holdings"] == ao
    for down in (lambda: None, lambda: []):                        # unreachable / empty: no change
        monkeypatch.setattr(af, "get_holdings", down)
        assert ma.sync_broker_holdings() == [] and kvstore["portfolios"]["Mrinal's Holdings"] == ao


def test_default_run_includes_radar_and_guard():
    src = open("alerts/check_alerts.py", encoding="utf-8").read()
    assert '"movers":    _movers_radar(state, today)' in src
    assert '"guard":     _holding_guard(state, today)' in src


def test_canary_gainers_probe(monkeypatch):
    import data.nse_movers as NM
    import scripts.provider_canary as pc
    monkeypatch.setattr(NM, "fetch_nse_gainers", lambda: [
        {"symbol": f"S{i}", "pct": 10 - i * 0.1, "price": 100, "turnover_cr": 5} for i in range(12)])
    res = pc.run_probes(pc.MOVERS_PROBES)[0]
    assert res.status == pc.OK and "12 gainers" in res.reason
    monkeypatch.setattr(NM, "fetch_nse_gainers", lambda: [])
    assert pc.run_probes(pc.MOVERS_PROBES)[0].status == pc.FAILED


def test_unknown_change_is_excluded_from_sector_median_not_counted_as_zero():
    scored = {f"S{i}.NS": {"sector": "IT", "return_1d": r, "price": 10, "ticker": f"S{i}.NS"}
              for i, r in enumerate([2.0, 4.0, None, 6.0])}
    (row,) = M.sector_moves(scored)
    assert row["names"] == 3 and row["median_pct"] == 4.0


def test_radar_now_pct_blank_when_unknown_and_caption_is_honest():
    from dashboard.views import todays_movers as T
    assert T.now_pct({"AAA": {"chg_pct": 1.5}}, "AAA") == 1.5
    assert T.now_pct({"AAA": {"chg_pct": None}}, "AAA") is None
    assert T.now_pct({}, "AAA") is None
    assert "not every stock that moved" in T.CAPTION


def test_parse_pasted_portfolio_rows():
    from utils.portfolios import parse_rows
    rows, bad = parse_rows("ticker,qty,avg\nITC, 50, 412.5\n\nTCS.NS\t2\t₹3500\nOOPS,x,1")
    assert [r["ticker"] for r in rows] == ["ITC.NS", "TCS.NS"] and rows[1]["avg_buy_price"] == 3500.0
    assert bad == ["OOPS,x,1"]


def test_keep_or_review_lines_and_concentration():
    from analysis import holding_review as R
    assert R.review_label(70, 65) == R.KEEP
    assert R.review_label(70, 65, flagged=True) == R.WATCH
    assert R.review_label(30, 30) == R.REVIEW and R.review_label(30, None, flagged=True) == R.REVIEW
    assert R.review_label(30, None) == R.WATCH and R.review_label(None, None) == R.WATCH
    rows = R.build_rows([{"symbol": "BALRAMCHIN", "value": 39.0, "score": 50},
                         {"symbol": "ITC", "value": 61.0, "score": 70}], {"ITC": 80}, {"BALRAMCHIN": "down 12%"})
    assert [r["symbol"] for r in rows] == ["ITC", "BALRAMCHIN"] and rows[1]["line"] == R.WATCH
    warn = R.concentration_warnings(rows)
    assert len(warn) == 2 and warn[1].startswith("BALRAMCHIN is 39%")


def test_line_to_act_and_replacements():
    from analysis import holding_review as R
    c = pd.Series([50.0, 60.0, 55.0, 40.0], index=pd.to_datetime(["2026-06-01", "2026-07-06", "2026-08-01", "2026-12-01"]))
    assert R.trailing_line(c, "2026-07-05") == (60.0, 55.2)
    assert R.trailing_line(c, "") == (60.0, 55.2) and R.trailing_line(c, "2027-01-01") is None
    scored = {"A.NS": {"score": 80, "lab_stage": 2, "sector": "Energy"},
              "B.NS": {"score": 90, "lab_stage": 2, "sector": "Energy"},
              "C.NS": {"score": 78, "lab_stage": 2, "sector": "IT"},
              "D.NS": {"score": 95, "lab_stage": 3, "sector": "IT"},
              "E.NS": {"score": 85, "lab_stage": 2, "sector": "IT"}}
    assert R.replacements(scored, {"E"}, "Energy") == ["C", "B", "A"]


def test_line_break_flags_once_per_peak(monkeypatch):
    import alerts.movers_alerts as ma
    kv = {}
    monkeypatch.setattr(ma, "_kv", lambda key, user="_system": kv.get(key))
    monkeypatch.setattr(ma, "_kv_set", lambda key, value: kv.__setitem__(key, value))
    monkeypatch.setattr(ma, "_holdings", lambda: ["VOGL"])
    import utils.portfolios as P
    monkeypatch.setattr(P, "all_rows", lambda pf=None: [{"ticker": "VOGL.NS", "date_bought": ""}])
    c = pd.Series([41.0, 44.0, 39.0], index=pd.to_datetime(["2026-12-18", "2026-12-19", "2026-12-20"]))
    monkeypatch.setattr(ma, "_past_closes", lambda s, t: c)
    hit = ma.line_breaks("2026-12-18")          # first seen today: the high since then is 44
    assert "under its 8% line ₹40.48" in hit["VOGL"] and kv["holding_first_seen"] == {"VOGL": "2026-12-18"}
    assert ma.line_breaks("2026-12-21") == {}   # same peak: flagged once
    monkeypatch.setattr(ma, "_where_held", lambda: {"VOGL": ["Papa"]})
    kv.pop("guard_line_flagged")
    assert ma.line_breaks("2026-12-21") == {}   # long-term (Papa): no trailing line


def test_long_term_reads_and_ideas():
    from analysis import holding_review as R
    assert R.long_term_label(None, None, None, None) == R.LT_WATCH
    assert R.long_term_label(30, None, True, 5) == R.LT_WATCH          # weak numbers, trend intact
    assert R.long_term_label(30, None, False, -25) == R.LT_REVIEW
    assert R.long_term_label(70, 3.0, True, 10) == R.LT_KEEP
    assert R.long_term_label(50, 3.0, True, 10) == R.LT_KEEP           # dividend payer, numbers OK
    up = pd.Series(range(1, 301), dtype=float)
    assert R.long_run_trend(up) == (True, pytest.approx(round((300 / 51 - 1) * 100, 1)))
    fund = {"ITC.NS": {"dy": 3.2, "pe": 25, "np_yoy": 8, "sales_yoy": 6},
            "CUPID.NS": {"pe": 45, "np_yoy": 60, "sales_yoy": 40, "de": 0.1},
            "SBIN.NS": {"dy": 2.5, "pb": 1.4, "financial": True},
            "HELD.NS": {"dy": 9, "pe": 5, "np_yoy": 1, "sales_yoy": 1}}
    ideas = R.long_term_ideas(fund, {"CUPID.NS": {"lab_stage": 2}}, {"HELD"})
    assert [s for s, _ in ideas["dividend"]] == ["ITC", "SBIN"]
    assert ideas["growth"] == [("CUPID", "sales +40%, profit +60%, debt/equity 0.1, P/E 45, in an uptrend")]
