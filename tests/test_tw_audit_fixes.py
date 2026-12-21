"""Tomorrow's Watchlist audit fixes (Dec 2026): snapshot currency, circuit
fallback without band data, split reversal cap, :prev copy, order-button gate."""
from __future__ import annotations

import ast
import datetime
import os
import sys
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from dashboard.shared import cache as cache_mod  # noqa: E402

_IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))


def _ist(y, m, d, hh, mm):
    return datetime.datetime(y, m, d, hh, mm, tzinfo=_IST)


# ── 3: a list made for a session that already traded is not "next session" ──
@pytest.mark.parametrize("now", [_ist(2026, 12, 1, 16, 10), _ist(2026, 12, 1, 18, 20)])
def test_monday_list_is_not_current_after_tuesday_close(now):
    gen = _ist(2026, 11, 30, 16, 30).isoformat()       # Mon post-close, made for Tue 1 Dec
    assert not cache_mod._tw_snapshot_current(gen, now=now)


def test_monday_list_is_current_until_tuesday_close():
    gen = _ist(2026, 11, 30, 16, 30).isoformat()
    assert cache_mod._tw_snapshot_current(gen, now=_ist(2026, 12, 1, 15, 0))


# ── 5: no band data, one-price day on a big move = locked circuit ──
def _frame(last_close, high_eq_low=True):
    idx = pd.bdate_range(end="2026-12-04", periods=300)
    c = np.full(300, 100.0)
    df = pd.DataFrame({"Open": c, "High": c * 1.01, "Low": c * 0.99, "Close": c, "Volume": 1e5}, index=idx)
    df.iloc[-1] = [last_close, last_close, last_close if high_eq_low else last_close * 0.97,
                   last_close, 1e5]
    return df


def test_locked_circuit_without_band_is_excluded():
    from analysis.edge_flags import list_exclusion
    assert list_exclusion(_frame(105.0), {}, today=datetime.date(2026, 12, 4))
    assert list_exclusion(_frame(95.0), {}, today=datetime.date(2026, 12, 4))


def test_normal_day_without_band_is_not_excluded():
    from analysis.edge_flags import list_exclusion
    today = datetime.date(2026, 12, 4)
    assert list_exclusion(_frame(102.0), {}, today=today) is None          # small move
    assert list_exclusion(_frame(105.0, high_eq_low=False), {}, today=today) is None  # traded a range


# ── 7: reversal tab keeps top n bullish AND top n bearish ──
def _fake_score(tk, **_kw):
    bull = tk.startswith("BULL")
    # bullish divergence: 35-58 score, mom >= 8, tech < 25; bearish: 45-68, mom < 5, tech >= 22
    sc, tech, mom = (50, 20, 10) if bull else (60, 24, 2)
    return SimpleNamespace(
        prior_high_20=200.0, price=100.0, score=sc, grade="B", action="HOLD", headline="h",
        entry=100.0, stop_loss=95.0, target=110.0, risk_reward=2.0, technical_score=tech,
        momentum_score=mom, volume_score=3, sentiment_score=5, horizon="", valid_until="",
        signals=[], key_levels={},
    )


def test_reversal_cap_split_bull_and_bear(monkeypatch):
    import analysis.score as score_mod
    import data.universe as uni_mod
    univ = [f"BULL{i}.NS" for i in range(20)] + [f"BEAR{i}.NS" for i in range(20)]
    monkeypatch.setattr(uni_mod, "get_universe", lambda name: list(univ))
    monkeypatch.setattr(score_mod, "score_stock", _fake_score)
    monkeypatch.setattr(cache_mod, "_list_exclusion", lambda tk, period="2y": None)
    monkeypatch.setattr(cache_mod, "_sector_ranks_tuple", lambda: ())
    cache_mod._tomorrow_watchlist.clear()
    try:
        out = cache_mod._tomorrow_watchlist(n=15)
    finally:
        cache_mod._tomorrow_watchlist.clear()
    rv = out["reversal_watch"]
    assert sum("Bearish" in p["signal_type"] for p in rv) == 15
    # bullish reversals are logged but not returned (owner, 22 Dec 2026)
    assert sum("Bullish" in p["signal_type"] for p in rv) == 0


# ── 10: :prev is only replaced by a different session's list ──
@pytest.mark.parametrize("prev_gen, copied", [
    ("2026-12-03T11:00:00+00:00", True),    # Thu evening list (for Fri) -> new Fri list (for Mon)
    ("2026-12-04T10:45:00+00:00", False),   # earlier run the same Fri evening: same session
])
def test_warm_copies_prev_only_on_new_session(monkeypatch, prev_gen, copied):
    import trade_store
    import scripts.warm_tomorrow_watchlist as w
    writes = []
    monkeypatch.setattr(trade_store, "kv_get",
                        lambda key, user_id=None: {"data": {"x": 1}, "generated_at": prev_gen})
    monkeypatch.setattr(trade_store, "kv_set",
                        lambda key, value, user_id=None: writes.append(key) or True)
    monkeypatch.setattr(trade_store, "snapshot_timestamp", lambda: "2026-12-04T11:00:00+00:00")
    monkeypatch.setattr(cache_mod, "_tomorrow_watchlist", lambda n=15: {
        "breakout_candidates": [], "breakdown_watch": [], "reversal_watch": [],
        "scan_time": "x", "n_universe": 825, "n_scored": 820, "scan_health": {}})
    monkeypatch.setattr(w, "_persist_breadth", lambda: None)
    monkeypatch.setattr(w, "_fill_open_orders", lambda: None)
    assert w.main() == 0
    assert (w._KV_KEY + ":prev" in writes) is copied
    assert w._KV_KEY in writes


# ── 1 / 6: order button only for BUY-class up-calls ──
def _page_funcs():
    path = os.path.join(_ROOT, "dashboard", "pages", "04_tomorrow_watchlist.py")
    tree = ast.parse(open(path, encoding="utf-8").read())
    keep = [n for n in tree.body if isinstance(n, ast.FunctionDef)
            and n.name in ("_is_bullish_item", "_not_buy_reason", "_can_order", "_header_label")]
    ns = {"_display_label": lambda a: a}
    exec(compile(ast.Module(body=keep, type_ignores=[]), path, "exec"), ns)
    return ns


@pytest.mark.parametrize("kind, sig, action, score, stage, can, label", [
    ("breakout", "🚀 Breakout setup", "BUY", 80, 2, True, "BUY"),
    ("reversal", "🔄 Bullish divergence", "BUY", 75, 2, True, "BUY"),
    ("reversal", "🔄 Bullish divergence", "REDUCE", 80, 2, False, "WATCH"),
    ("reversal", "🔄 Bullish divergence", "CAUTION", 80, 2, False, "WATCH"),
    ("reversal", "🔄 Bearish divergence", "BUY", 80, 2, False, "WATCH · bearish setup"),
    ("breakdown", "🔻 Breakdown risk", "EXIT", 80, 2, False, "WATCH · bearish setup"),
    # high bar (owner, 17 Dec 2026): a BUY needs score 75+ AND lab trend stage 2
    ("breakout", "🚀 Breakout setup", "BUY", 70, 2, False, "WATCH · under the buy bar"),
    ("breakout", "🚀 Breakout setup", "STRONG BUY", 85, 3, False, "WATCH · under the buy bar"),
    ("breakout", "🚀 Breakout setup", "BUY", 80, None, False, "WATCH · under the buy bar"),
])
def test_order_gate_and_header(kind, sig, action, score, stage, can, label):
    f = _page_funcs()
    it = {"signal_type": sig, "action": action, "score": score, "lab_stage": stage}
    assert f["_can_order"](it, kind) is can
    assert f["_header_label"](it, kind) == label
