"""tools/main_vs_lab.py: the Main vs Lab scoreboard's maths and wording (offline, no DB)."""
import pandas as pd

from tools import main_vs_lab as mvl


def _ledger(n, day0, ret, nifty, ew=None, verdict="BUY", days=10):
    rows = []
    for i in range(n):
        d = (pd.Timestamp(day0) + pd.Timedelta(days=i % days)).date().isoformat()
        rows.append({"logged_date": d, "logged_at": d + "T10:00", "ticker": f"T{i}.NS",
                     "verdict": verdict, "source": "top_picks",
                     **{f"ret_{h}d": ret for h in mvl.HORIZONS},
                     **{f"nifty_ret_{h}d": nifty for h in mvl.HORIZONS},
                     **{f"ew_ret_{h}d": ew for h in mvl.HORIZONS}})
    return pd.DataFrame(rows)


def test_buy_stats_counts_only_buys_against_both_benchmarks():
    df = pd.concat([_ledger(4, "2026-12-01", 3.0, 1.0, 2.0),
                    _ledger(3, "2026-12-01", -9.0, 0.0, 0.0, verdict="WATCH")])
    s = mvl.buy_stats(df)[5]
    assert s["n"] == 4 and s["vs_nifty"] == 2.0 and s["vs_avg"] == 1.0 and s["ahead_avg"] == 100.0


def test_fill_ew_uses_main_average_stock_for_lab_rows():
    lab = _ledger(2, "2026-12-01", 2.0, 0.0, None, days=1)
    ew = pd.DataFrame([{"logged_date": "2026-12-01", **{f"ew_ret_{h}d": 0.5 for h in mvl.HORIZONS}}])
    assert mvl.buy_stats(mvl.fill_ew(lab, ew))[20]["vs_avg"] == 1.5


def test_same_dates_for_both_apps():
    main = _ledger(5, "2026-11-01", 1.0, 0.0, 0.0)
    lab = _ledger(5, "2026-12-01", 1.0, 0.0, 0.0)
    start = mvl.common_start(main, lab)
    assert start == "2026-12-01"
    assert mvl.since(main, start).empty
    assert mvl.common_start(main, pd.DataFrame()) is None


def test_ahead_line_needs_enough_picks_then_names_the_leader():
    small = mvl.buy_stats(_ledger(5, "2026-12-01", 1.0, 0.0, 0.0))
    assert "too early to say" in mvl.ahead_line(small, small)
    main = mvl.buy_stats(_ledger(40, "2026-11-01", 3.0, 0.0, 1.0, days=20))
    lab = mvl.buy_stats(_ledger(40, "2026-11-01", 1.2, 0.0, 1.0, days=20))
    line = mvl.ahead_line(main, lab)
    assert "Ahead: Main" in line and "20 days" in line and "40 picks" in line
    assert "Ahead: level" in mvl.ahead_line(main, main)


def test_trade_stats_after_charges_and_vs_average_stock():
    daily = {"2026-12-01": {"avg_stock": 100.0}, "2026-12-10": {"avg_stock": 102.0}}
    trades = pd.DataFrame([
        {"status": "CLOSED", "price": 100.0, "exit_price": 110.0, "quantity": 100,
         "timestamp": "2026-12-02 09:15:00", "exit_time": "2026-12-10 15:30:00"},
        {"status": "OPEN", "price": 50.0, "exit_price": None, "quantity": 10,
         "timestamp": "2026-12-09 09:15:00", "exit_time": None}])
    s = mvl.trade_stats(trades, daily)
    assert s["closed"] == 1 and s["open"] == 1 and s["wins"] == 1
    assert 9.0 < s["net_pct"] < 10.0          # 10% gross less charges (DP fee weighs on a ₹10k trade)
    assert abs(s["vs_avg"] - (s["net_pct"] - 2.0)) < 1e-9


def test_book_equity_since_start_vs_average_stock():
    daily = {"2026-12-01": {"books": {"main": 1_000_000.0}, "avg_stock": 100.0},
             "2026-12-05": {"books": {"main": 1_050_000.0, "dip": 990_000.0}, "avg_stock": 101.0}}
    eq = {k: (e, p, a, f) for k, e, p, a, f in mvl.book_equity(daily)}
    assert round(eq["main"][1], 2) == 5.0 and round(eq["main"][2], 2) == 1.0
    assert eq["dip"][3] == "2026-12-05" and eq["dip"][2] == 0.0


def test_render_has_the_section_and_every_part():
    b = mvl.buy_stats(_ledger(3, "2026-12-01", 1.0, 0.0, 0.0))
    tw = mvl.tw_stats(pd.DataFrame())
    out = mvl.render({"start": "2026-12-01", "tw_start": None, "notes": ["lab trades unavailable (X)"],
                      "buy": {"Main": b, "Lab": b}, "tw": {"Main": tw, "Lab": tw},
                      "books": [("Main", "App picks", mvl.trade_stats(pd.DataFrame(), {}))],
                      "equity": []})
    for part in ("## Main vs Lab, side by side", "Ahead:", "BUY + STRONG BUY", "Tomorrow's Watchlist",
                 "Paper books after charges", "lab trades unavailable"):
        assert part in out


def test_short_message_has_both_lists_for_both_apps():
    buy = {h: {"vs_avg": 0.9, "n_ew": 388, "sessions": 8} for h in mvl.HORIZONS}
    tw = {"net_vs_avg": -1.24, "buy_n": 40}
    none = {"net_vs_avg": None, "buy_n": 0}
    text = mvl.short({"buy": {"Main": buy, "Lab": buy}, "tw": {"Main": tw, "Lab": none}})
    assert "Tomorrow's Watchlist" in text and "• Main: 1.2% behind (40 picks)" in text
    assert "• Main: 0.9% ahead (388 picks)" in text and "• Lab: no results yet" in text
    assert "Ahead: too early to say" in text
