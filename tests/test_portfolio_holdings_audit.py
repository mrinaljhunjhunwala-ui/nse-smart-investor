"""Audit 2026-11: My Portfolio rows for holdings that could not be scored or quoted."""
import analysis.portfolio_manager as pm_mod
from analysis.portfolio_manager import NO_DATA, PortfolioManager, today_rupees


def _pm():
    p = PortfolioManager.__new__(PortfolioManager)
    return p


def test_today_rupees_is_measured_from_the_previous_close():
    assert today_rupees(110, 10, 10.0) == 100.0          # was 110 (price x chg%)
    assert today_rupees(90, 10, -10.0) == -100.0
    assert today_rupees(110, 10, None) is None


def test_unscored_holding_is_not_a_hold_50(monkeypatch):
    import analysis.score as S
    monkeypatch.setattr(S, "score_stock", lambda *a, **k: (_ for _ in ()).throw(ConnectionError("yahoo")))
    h = _pm()._score_holding({"ticker": "ABC.NS", "quantity": 10, "avg_buy_price": 100,
                              "date_bought": "2026-01-02"}, {})
    assert h.error and h.action == NO_DATA and h.today_chg_pct is None    # was HOLD, 50/90, 0.00%


def test_missing_quote_is_not_zero_percent(monkeypatch):
    import analysis.score as S
    import utils.live_price as LP

    class CS:
        price, score, grade, action, headline, narrative, sector = 100.0, 60, "B", "HOLD", "", "", "IT"
        stop_loss, target, risk_reward = 95.0, 110.0, 2.0
    monkeypatch.setattr(S, "score_stock", lambda *a, **k: CS())
    monkeypatch.setattr(LP, "get_live_quote", lambda t: None)
    h = _pm()._score_holding({"ticker": "ABC.NS", "quantity": 10, "avg_buy_price": 100,
                              "date_bought": "2026-01-02"}, {})
    assert not h.error and h.today_chg_pct is None                   # was 0.0, shown as "+0.00%"


def test_page_keeps_unscored_holding_out_of_posture_and_signal_monitor(monkeypatch):
    import socket

    from streamlit.testing.v1 import AppTest

    import dashboard.shared.pin_gate as pg
    import dashboard.shared.trade_utils as tu
    from tests import test_my_portfolio_layout as L

    monkeypatch.setattr(socket.socket, "connect", lambda *a, **k: (_ for _ in ()).throw(OSError("blocked")))
    monkeypatch.setattr(pg, "require_pin", lambda *a, **k: None)
    monkeypatch.setattr(tu, "load_manual_holdings", lambda *a: [dict(h) for h in L._HOLDINGS])
    monkeypatch.setattr(tu, "_portfolio_live_prices", lambda tickers: {})
    saved = {}
    monkeypatch.setattr(tu, "load_signal_monitor_state", lambda: {"BBB.NS": "CAUTION"})
    monkeypatch.setattr(tu, "save_signal_monitor_state", lambda a: saved.update(a))

    def _summary():
        s = L._summary()
        b = s.holdings[1]
        b.error, b.action, b.score, b.current_price, b.today_chg_pct = "yahoo", NO_DATA, 0.0, 0.0, None
        return s

    class _FakePM:
        def __init__(self, path):
            self.holdings_raw = [dict(h) for h in L._HOLDINGS]

        def mark_to_market(self, parallel=True):
            return _summary()
    monkeypatch.setattr(pm_mod, "PortfolioManager", _FakePM)
    at = AppTest.from_file(L._PAGE, default_timeout=180).run()
    assert not at.exception, at.exception
    html = "\n".join(str(m.value) for m in at.markdown)
    assert "Portfolio posture" in html and "2 holdings" in html     # the unscored one is not counted
    assert saved.get("BBB.NS") == "CAUTION"                          # last known action kept, no fake flip


# ── Audit 2026-12 ────────────────────────────────────────────────────────────

def test_unpriced_holding_is_none_not_break_even(monkeypatch):
    import analysis.score as S
    monkeypatch.setattr(S, "score_stock", lambda *a, **k: (_ for _ in ()).throw(ConnectionError("yahoo")))
    h = _pm()._score_holding({"ticker": "ABC.NS", "quantity": 10, "avg_buy_price": 100,
                              "date_bought": "2026-01-02"}, {})
    assert (h.current_price, h.current_value, h.pnl, h.pnl_pct) == (None, None, None, None)
    assert h.stop_loss is None and h.target is None     # was avg*0.92 / avg*1.15


def test_contrib_pcts_dash_when_book_pnl_is_tiny():
    from analysis.portfolio_manager import contrib_pcts
    assert contrib_pcts([60.0, 40.0], 1000.0) == [60.0, 40.0]
    assert contrib_pcts([505.0, -500.0], 10000.0) == [None, None]   # 5 < 1% of 10000
    assert contrib_pcts([], 0) == []


def test_split_bonus_parser_and_exdate_filter():
    from datetime import datetime

    from data.nse_corp_info import split_bonus_actions
    ci = {"corporate_actions": {"data": [
        {"purpose": "Face Value Split (Sub-Division) - From Rs 2/- Per Share To Re 1/- Per Share",
         "exdate": "15-Mar-2026"},
        {"purpose": "Bonus 1:1", "exdate": "2026-05-10"},
        {"purpose": "Bonus 1:2", "exdate": "01-Jan-2025"},           # before purchase
        {"purpose": "Dividend - Rs 5 Per Share", "exdate": "01-Apr-2026"},
    ]}}
    got = split_bonus_actions(ci, datetime(2026, 1, 2))
    assert got == [{"kind": "BONUS", "exdate": "2026-05-10", "ratio": "1:1"},
                   {"kind": "SPLIT", "exdate": "2026-03-15", "ratio": "face value ₹2 → ₹1"}]
    assert split_bonus_actions({}, datetime(2026, 1, 2)) == []


def _run_page(monkeypatch, mutate):
    import socket

    from streamlit.testing.v1 import AppTest

    import dashboard.shared.cache as C
    import dashboard.shared.pin_gate as pg
    import dashboard.shared.trade_utils as tu
    from tests import test_my_portfolio_layout as L

    monkeypatch.setattr(socket.socket, "connect", lambda *a, **k: (_ for _ in ()).throw(OSError("blocked")))
    monkeypatch.setattr(pg, "require_pin", lambda *a, **k: None)
    monkeypatch.setattr(tu, "load_manual_holdings", lambda *a: [dict(h) for h in L._HOLDINGS])
    monkeypatch.setattr(tu, "_portfolio_live_prices", lambda tickers: {})
    monkeypatch.setattr(tu, "load_signal_monitor_state", lambda: {})
    monkeypatch.setattr(tu, "save_signal_monitor_state", lambda a: None)
    monkeypatch.setattr(C, "holding_split_bonus", lambda t, s: [])

    def _summary():
        s = L._summary()
        mutate(s)
        return s

    class _FakePM:
        def __init__(self, path):
            self.holdings_raw = [dict(h) for h in L._HOLDINGS]

        def mark_to_market(self, parallel=True):
            return _summary()
    monkeypatch.setattr(pm_mod, "PortfolioManager", _FakePM)
    at = AppTest.from_file(L._PAGE, default_timeout=180).run()
    assert not at.exception, at.exception
    return at, "\n".join(str(m.value) for m in at.markdown), " ".join(str(c.value) for c in at.caption)


def test_page_unpriced_holding_caption_and_no_fake_levels(monkeypatch):
    def mutate(s):
        b = s.holdings[0]                       # AAA: the card selected by default
        b.error, b.action, b.score = "yahoo", NO_DATA, 0.0
        b.current_price = b.current_value = b.pnl = b.pnl_pct = b.stop_loss = b.target = None
        b.today_chg_pct = None
        s.errored_tickers = ["AAA.NS"]
        s.best_holding = s.holdings[2]          # mark_to_market never picks an unpriced one
    at, html, caps = _run_page(monkeypatch, mutate)
    assert "1 holding(s) not priced, left out of totals: AAA" in caps
    picker = next(s for s in at.selectbox if "Holding detail" in s.label)
    picker.select(len(picker.options) - 1).run()          # NO DATA sorts last
    assert not at.exception, at.exception
    html = "\n".join(str(m.value) for m in at.markdown)
    assert "— not priced" in html and "default −5% SL" not in html and "SL ₹" not in html


def test_page_today_is_none_without_prev_close(monkeypatch):
    def mutate(s):
        for h in s.holdings:
            h.today_chg_pct = None
    at, html, caps = _run_page(monkeypatch, mutate)
    assert "₹0</span>" not in html
    assert "0 of 3 priced holdings have a previous close" in caps


def test_best_performer_negative_has_no_forced_plus(monkeypatch):
    def mutate(s):
        s.best_holding = s.holdings[1]          # BBB is down 5%
    at, html, caps = _run_page(monkeypatch, mutate)
    assert "+-5.0%" not in html and "-5.0% · ₹-100" in html
