"""A stale trading.watchlist_at_open (kept in sys.modules across a Cloud
redeploy, before default_limit existed) must not crash the order popover:
that AttributeError stopped Tomorrow's Watchlist inside the Breakout tab, so
every later tab rendered empty."""
from __future__ import annotations

import os
import sys
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import trading.watchlist_at_open as wao  # noqa: E402
from dashboard.shared import trade_utils  # noqa: E402


def test_order_for_open_reloads_stale_module(monkeypatch):
    monkeypatch.delattr(wao, "default_limit")   # simulate the pre-#432 module
    fake_st = mock.MagicMock()
    fake_st.number_input.side_effect = [101.0, 1]
    fake_st.button.return_value = False
    monkeypatch.setattr(trade_utils, "st", fake_st)
    trade_utils._order_for_open("AAA.NS", 100.0, 95.0, 110.0, "r", "k", "acct", "m")
    assert hasattr(sys.modules["trading.watchlist_at_open"], "default_limit")
    assert fake_st.number_input.call_args_list[0].kwargs["value"] == 100.5
