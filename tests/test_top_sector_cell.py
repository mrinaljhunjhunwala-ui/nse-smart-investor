"""Command Centre: the box beside Nifty 50 shows the day's best sector index, not a fixed Bank Nifty."""
from dashboard.shared.breadth_panel import top_sector_cell


def test_picks_the_biggest_gainer():
    idx = {"NIFTY 50": (25000.0, 3.0), "BANK NIFTY": (52000.0, 0.2), "NIFTY IT": (40000.0, 1.8)}
    assert top_sector_cell(idx) == ("Top sector · IT", 40000.0, 1.8)


def test_all_sectors_down_is_not_called_a_gainer():
    idx = {"BANK NIFTY": (52000.0, -1.2), "NIFTY IT": (40000.0, -0.1)}
    assert top_sector_cell(idx) == ("Least fallen · IT", 40000.0, -0.1)


def test_no_sector_quotes():
    assert top_sector_cell({"NIFTY 50": (25000.0, 1.0)}) is None
