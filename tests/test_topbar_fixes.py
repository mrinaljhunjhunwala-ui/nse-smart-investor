"""Top-bar audit fixes: unknown change dropped, flat change neutral, special sessions open."""
from datetime import datetime

from dashboard.shared import chart_helpers as ch
from dashboard.shared import market_hours as mh


def test_chg_style_flat_is_neutral_no_arrow():
    assert ch._chg_style(0.0) == ("var(--dim)", "")
    assert ch._chg_style(0.004) == ("var(--dim)", "")
    assert ch._chg_style(0.5) == ("var(--bull)", "▲")
    assert ch._chg_style(-0.5) == ("var(--bear)", "▼")


def test_index_constituents_skip_unknown_change(monkeypatch):
    import data.universe as uni
    import utils.live_price as lp
    monkeypatch.setattr(uni, "get_universe", lambda k: ["AAA.NS", "BBB.NS"])
    monkeypatch.setattr(lp, "get_live_prices_batch", lambda t, max_workers=12: {
        "AAA.NS": {"price": 10.0, "chg_pct": 1.0},
        "BBB.NS": {"price": 20.0, "chg_pct": None}})
    ch._index_constituent_rows.clear()
    assert ch._index_constituent_rows("NIFTY 50") == [("AAA", 10.0, 1.0)]


def test_special_session_shows_open_on_saturday():
    sat = datetime(2025, 2, 1, 11, 0, tzinfo=mh._IST)   # Budget Saturday, in SPECIAL_SESSIONS
    assert mh.market_session(sat) == "open"
    assert mh.is_market_open(sat)
    plain_sat = datetime(2025, 2, 8, 11, 0, tzinfo=mh._IST)
    assert mh.market_session(plain_sat) == "weekend"
