"""tests/test_lab_hints.py — Top Picks' information-only hints (analysis/lab/hints.py). Pure, offline."""
from __future__ import annotations

import datetime as dt

from analysis.lab import hints as h

SUN = dt.date(2026, 12, 13)


def test_hold_hint_only_quotes_windows_the_study_marked_reliable():
    txt = h.hold_hint(88, 2)   # lab 85+, stage 2: only 4 months passed t > 2 with both halves positive
    assert txt.startswith("Stocks like this beat the average stock most when held 4 months (the longest hold")
    assert "+2.5% ahead of it after costs" in txt and "At 2–3 months they were ahead too, but not reliably" in txt
    assert "Under 1 month, charges ate the gain" in txt and "fell more than 21%" in txt
    assert "+1.6%" in h.hold_hint(91, 2, "third")
    for total, stage in ((75, 2), (30, 4), (60, None)):
        assert h.hold_hint(total, stage).startswith("No holding period beat the average stock reliably")
    assert h.hold_hint(None) is None


def test_span_words():
    assert h._span(["4m"]) == "4 months" and h._span(["2m", "3m", "4m"]) == "2–4 months"
    assert h._span(["2w", "1m"]) == "2 weeks to 1 month" and h._span(["1m", "3m"]) == "1 month and 3 months"


def test_news_badge():
    rows = [{"symbol": "TCS", "date": "2026-12-11", "rating": "good", "reason": "Profit up 45%"},
            {"symbol": "TCS", "date": "2026-11-20", "rating": "bad", "reason": "Profit down 30%"},
            {"symbol": "INFY", "date": "2026-12-11", "rating": "routine", "reason": "Board meeting"},
            {"symbol": "WIPRO", "date": "2026-12-01", "rating": "good", "reason": "Order win"}]
    assert h.news_badge(rows, "TCS.NS", SUN) == ("🔴", "Profit down 30%")      # a warning outweighs good news
    assert h.news_badge(rows[:1], "TCS.NS", SUN) == ("🟢", "Profit up 45%")
    assert h.news_badge(rows, "INFY.NS", SUN) is None                         # routine: no badge
    assert h.news_badge(rows, "WIPRO.NS", SUN) is None                        # good news 12 days old
    assert h.news_badge(rows[1:2], "TCS", dt.date(2026, 12, 21)) is None      # bad news after 30 days
    assert h.news_badge([], "TCS.NS", SUN) is None and h.news_badge(None, "TCS.NS", SUN) is None


def test_hold_hint_main_score_uses_the_studys_main_bands():
    # Main 0-90 score, BUY 65-80 band: no window passed the study's bar, so it says so plainly.
    assert h.current_band(70) == "BUY 65-80" and h.current_band(81) == "STRONG BUY 80+"
    assert h.current_band(24.9) == "EXIT <25" and h.current_band(52) == "WATCHLIST 52-65"
    assert h.hold_hint(70, 2, "current").startswith("No holding period beat the average stock reliably")
    assert h.hold_hint(None, 2, "current") is None


def test_lab_row_reads_a_fresh_scan_only():
    snap = {"date": "2026-12-11", "rows": [{"ticker": "TCS.NS", "score": {"total": 88, "action": "BUY",
                                                                           "stage": 2}}]}
    row = h.lab_row(snap, "TCS", SUN)
    assert row["score"]["total"] == 88 and row["as_of"] == "2026-12-11"
    assert h.lab_row(snap, "INFY.NS", SUN) is None                       # not in the scan
    assert h.lab_row(snap, "TCS.NS", SUN + dt.timedelta(days=10)) is None  # too old to trust
    assert h.lab_row(None, "TCS.NS", SUN) is None and h.lab_row({"rows": "x"}, "TCS.NS", SUN) is None


def test_agree_line():
    assert h.agree_line("BUY", "BUY") == "Both say BUY."
    assert h.agree_line("BUY", "WATCH") == "Main says BUY, Lab says WATCH."
