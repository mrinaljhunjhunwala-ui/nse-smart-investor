"""App picks from 18 Dec 2026: hold till the score fades + 15% stop (owner, 17 Dec 2026).

Same exit rule as the Dec 2026 score face-off book "current score, fade + 15% stop":
score below 40 or a downtrend (stage 4), checked on the week's last session, 120 sessions
at most, and a stop 15% under the price paid. Older App picks keep their old plan."""
from __future__ import annotations

import datetime as dt

import numpy as np
import pandas as pd
import pytest

from trading import watchlist_at_open as wao

ACCT = "My Account"
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
FRI = dt.date(2026, 12, 18)          # first fill day under the new rule; the week's last session


@pytest.fixture
def store(tmp_path, monkeypatch):
    import trade_store
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(trade_store, "_SQLITE_PATH", str(tmp_path / "fade.db"))
    trade_store.ensure_schema()
    return trade_store


def _bars(rows):
    return pd.DataFrame({"Open": [r[1] for r in rows], "High": [r[2] for r in rows],
                         "Low": [r[3] for r in rows], "Close": [r[4] for r in rows]},
                        index=pd.to_datetime([r[0] for r in rows]))


def _trend(end=None, start=None, n=260, up=True):
    idx = pd.bdate_range(end=end, periods=n) if end else pd.bdate_range(start=start, periods=n)
    c = np.linspace(50, 100, n) if up else np.linspace(150, 100, n)
    return pd.DataFrame({"Open": c, "High": c * 1.01, "Low": c * 0.99, "Close": c}, index=idx)


def _at(day, hh=18):
    return dt.datetime(day.year, day.month, day.day, hh, 0, tzinfo=IST)


# ── fills ─────────────────────────────────────────────────────────────────────

def test_new_rule_fill_gets_a_15pct_stop_and_no_target(store):
    wao.queue_order("NEW.NS", 100, 95, 110, 10, ACCT, logged_date=dt.date(2026, 12, 17))
    # opens 100, dips below the old 95 stop: under the new rule that is just normal wobble
    c = wao.process_orders(today=FRI, history_fn={"NEW.NS": _bars([("2026-12-18", 100, 101, 93, 96)])}.get)
    assert c["filled"] == 1 and c["gapped"] == 0
    row = store.load_by_account(ACCT).iloc[0]
    assert row["status"] == "OPEN" and row["sl"] == 85.0 and pd.isna(row["tp"])
    assert "15%" in row["reason"] and "below 40" in row["reason"]


def test_old_rule_fill_keeps_its_plan(store):
    wao.queue_order("OLD.NS", 100, 95, 110, 10, ACCT, logged_date=dt.date(2026, 12, 16))
    wao.process_orders(today=dt.date(2026, 12, 17),
                       history_fn={"OLD.NS": _bars([("2026-12-17", 100, 101, 99, 100)])}.get)
    row = store.load_by_account(ACCT).iloc[0]
    assert row["sl"] == 95.0 and row["tp"] == 110.0


# ── the weekly fade check ───────────────────────────────────────────────────

def _open(store, tk, ts="2026-12-18T09:15:00", strategy=wao.STRATEGY):
    return store.open_trade(tk, 100.0, 10, 85.0, None, account=ACCT, strategy=strategy, timestamp=ts)


def _status(store):
    return store.load_by_account(ACCT).set_index("ticker")


def test_sells_on_a_faded_score_or_a_downtrend_at_the_week_end_close(store):
    for tk in ("FADED.NS", "DOWN.NS", "STRONG.NS"):
        _open(store, tk)
    _open(store, "OLDRULE.NS", ts="2026-12-17T09:15:00")             # old rule: not touched
    _open(store, "MINE.NS", strategy="Manual")                         # owner's own pick: not touched
    bars = {"FADED.NS": _trend(end=FRI), "DOWN.NS": _trend(end=FRI, up=False),
            "STRONG.NS": _trend(end=FRI), "OLDRULE.NS": _trend(end=FRI), "MINE.NS": _trend(end=FRI)}
    scores = {"FADED.NS": 35.0, "DOWN.NS": 55.0, "STRONG.NS": 62.0, "OLDRULE.NS": 10.0, "MINE.NS": 10.0}
    out = wao.fade_exits(now=_at(FRI), score_fn=scores.get, history_fn=bars.get)
    assert sorted(o["ticker"] for o in out) == ["DOWN.NS", "FADED.NS"]
    df = _status(store)
    assert df.loc["FADED.NS", "status"] == "CLOSED" and df.loc["FADED.NS", "exit_price"] == 100.0
    assert "faded to 35/90" in df.loc["FADED.NS", "exit_reason"]
    assert df.loc["FADED.NS", "exit_time"] == "2026-12-18T15:30:00"
    assert "downtrend" in df.loc["DOWN.NS", "exit_reason"]
    assert (df.loc[["STRONG.NS", "OLDRULE.NS", "MINE.NS"], "status"] == "OPEN").all()


def test_fade_waits_for_the_week_end_and_for_the_close(store):
    _open(store, "FADED.NS")
    calls = []

    def score(tk):
        calls.append(tk)
        return 20.0
    mon = dt.date(2026, 12, 21)
    assert wao.fade_exits(now=_at(mon), score_fn=score, history_fn=lambda t: _trend(end=mon)) == []
    assert wao.fade_exits(now=_at(FRI, hh=11), score_fn=score,          # market still open
                          history_fn=lambda t: _trend(end=FRI)) == []
    assert calls == [] and _status(store).loc["FADED.NS", "status"] == "OPEN"


def test_no_score_means_no_sale_and_each_session_is_checked_once(store):
    _open(store, "NODATA.NS")
    _open(store, "STRONG.NS")
    calls = []

    def score(tk):
        calls.append(tk)
        return None if tk == "NODATA.NS" else 70.0
    bars = lambda t: _trend(end=FRI)                                    # noqa: E731
    assert wao.fade_exits(now=_at(FRI), score_fn=score, history_fn=bars) == []
    assert wao.fade_exits(now=_at(FRI, hh=20), score_fn=score, history_fn=bars) == []
    assert sorted(calls) == ["NODATA.NS", "NODATA.NS", "STRONG.NS"]     # only the unscored one is retried
    assert (_status(store)["status"] == "OPEN").all()


def test_sold_after_120_sessions_even_mid_week(store):
    _open(store, "LONG.NS")
    bars = _trend(start=FRI, n=121)                                     # fill day + 120 more sessions
    last = bars.index[-1].date()
    out = wao.fade_exits(now=_at(last), score_fn=lambda t: 80.0, history_fn=lambda t: bars)
    assert [o["ticker"] for o in out] == ["LONG.NS"]
    assert "120 sessions" in _status(store).loc["LONG.NS", "exit_reason"]


# ── App picks vs My picks ────────────────────────────────────────────────────

def test_source_split_keeps_old_and_new_rule_app_picks_apart():
    t = pd.DataFrame([
        {"ticker": "A.NS", "strategy": wao.STRATEGY, "price": 100, "status": "CLOSED", "exit_price": 90,
         "timestamp": "2026-12-10T09:15:00"},
        {"ticker": "B.NS", "strategy": wao.STRATEGY, "price": 100, "status": "OPEN", "exit_price": None,
         "timestamp": "2026-12-18T09:15:00"},
        {"ticker": "C.NS", "strategy": "Manual", "price": 50, "status": "CLOSED", "exit_price": 60,
         "timestamp": "2026-12-18T10:00:00"},
    ])
    s = wao.source_split(t, {"B.NS": 105})
    assert list(s) == [wao.LABEL_OLD_RULE, wao.LABEL_NEW_RULE, "My picks"]
    assert s[wao.LABEL_OLD_RULE]["avg_pct"] == -10.0 and s[wao.LABEL_NEW_RULE]["avg_pct"] == 5.0
    assert "winding down" in wao.LABEL_OLD_RULE and "new rule from 17 Dec" in wao.LABEL_NEW_RULE


def test_buy_pick_checklist_shows_the_hold_plan_not_risk_reward():
    from dashboard.shared.picks_ui import pick_pointers
    pick = {"entry": 2130.0, "sl": 1983.0, "tp": 2582.0, "rr": 3.1}
    buy = pick_pointers(pick, hold=True)[-1][1]
    assert buy == "Plan: entry ₹2,130, stop ₹1,810 (15% below); hold till the score falls below 40"
    assert "Risk:Reward" in pick_pointers(pick)[-1][1]          # weakest-trend cards keep their levels
