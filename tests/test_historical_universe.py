"""Offline tests for data.historical_universe (point-in-time Nifty 500 membership)."""
import datetime as dt

import pandas as pd

from data import historical_universe as hu
from data.historical import build_membership as bm


def _csv(tmp_path, body):
    p = tmp_path / "m.csv"
    p.write_text("symbol,start_date,end_date,source\n" + body, encoding="utf-8")
    return str(p)


def test_members_on_respects_start_end_and_open_end(tmp_path):
    p = _csv(tmp_path, "OLD,2017-01-31,2019-03-29,t\nNEW,2019-03-29,,t\nALWAYS,2017-01-31,,t\n")
    assert hu.members_on("2017-01-30", p) == []
    assert hu.members_on("2018-06-01", p) == ["ALWAYS", "OLD"]
    assert hu.members_on("2019-03-29", p) == ["ALWAYS", "NEW", "OLD"]  # both edges inclusive
    assert hu.members_on(pd.Timestamp("2019-04-01"), p) == ["ALWAYS", "NEW"]
    assert hu.all_symbols_ever(p) == ["ALWAYS", "NEW", "OLD"]


def test_build_intervals_monthly_and_gap_midpoint():
    d = dt.date
    snaps = [(d(2020, 1, 31), {"A", "B"}, "nse_monthly_pdf"), (d(2020, 2, 29), {"A"}, "nse_monthly_pdf"),
             (d(2020, 3, 31), {"A", "B"}, "nse_monthly_pdf"), (d(2021, 3, 31), {"A"}, "wayback_csv")]
    rows = {(s, a, b) for s, a, b, _ in bm.build(snaps, first_day=d(2020, 1, 31))}
    assert ("B", d(2020, 1, 31), d(2020, 1, 31)) in rows          # left after Jan: last seen Jan 31
    assert ("B", d(2020, 3, 31), d(2020, 9, 29)) in rows          # re-entered Mar, gone by the 12-month gap: midpoint
    assert ("A", d(2020, 1, 31), "") in rows


def test_canon_follows_rename_only_when_after_snapshot():
    ch = [("OLDCO", "NEWCO", dt.date(2020, 5, 1)), ("NEWCO", "NEWER", dt.date(2022, 1, 1))]
    assert bm.canon("OLDCO", dt.date(2019, 1, 1), ch) == "NEWER"
    assert bm.canon("OLDCO", dt.date(2021, 1, 1), ch) == "OLDCO"  # symbol reused after the change: untouched


def test_shipped_data_sane():
    syms = hu.all_symbols_ever()
    assert len(syms) > 500  # current members plus removed names
    for day in ("2017-06-30", "2020-03-31", "2024-12-31"):
        assert 380 <= len(hu.members_on(day)) <= 520
