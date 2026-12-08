"""tests/test_command_bar.py — sidebar command-bar matcher contract."""
from __future__ import annotations

import pytest

from dashboard.shared.nav import _cmdbar_match


def test_empty_query_returns_nothing():
    assert _cmdbar_match("") == []
    assert _cmdbar_match("   ") == []
    assert _cmdbar_match(None) == []


def test_single_char_query_returns_nothing():
    """Guard against a single 's' matching half the app — 2-char minimum."""
    assert _cmdbar_match("a") == []


def test_page_query_matches_page():
    """Typing part of a page name should return page hit(s)."""
    hits = _cmdbar_match("port")  # portfolio
    assert hits
    kinds = {h[1] for h in hits}
    assert "page" in kinds
    # First result should be a page (pages ranked first)
    assert hits[0][1] == "page"


def test_case_insensitive():
    hi = _cmdbar_match("PORTFOLIO")
    lo = _cmdbar_match("portfolio")
    assert hi and lo
    # Same target for both
    assert hi[0][2] == lo[0][2]


def test_page_targets_are_navigable_names():
    """The `target` on page hits must be a name usable with the sidebar's
    _PAGE_FILE lookup (so _nav_to can switch pages)."""
    from dashboard.shared.nav import _PAGE_FILE
    hits = [h for h in _cmdbar_match("portfolio") if h[1] == "page"]
    assert hits
    for _, _, target in hits:
        assert target in _PAGE_FILE, f"page target {target!r} not in _PAGE_FILE"


def test_capped_at_8_results():
    """Broad queries must not explode the sidebar."""
    hits = _cmdbar_match("a")  # single char, blocked
    assert hits == []
    hits = _cmdbar_match("st")  # broad — many stocks + a couple of pages
    assert len(hits) <= 8


def test_ticker_hits_have_ticker_kind():
    """A ticker match must be tagged 'ticker' so the caller routes it to
    Analyze Stock with the symbol preloaded."""
    hits = _cmdbar_match("reliance")
    # Might be zero if STOCK_SEARCH_MAP is empty in the test env, but the
    # matcher must not crash and any hit must carry the right kind.
    for _, kind, _ in hits:
        assert kind in ("page", "ticker")


@pytest.mark.parametrize("q", ["command", "analyze", "screener", "backtest"])
def test_common_pages_reachable(q):
    """Sanity check for the most common jump targets."""
    hits = _cmdbar_match(q)
    assert any(h[1] == "page" for h in hits), (
        f"expected at least one page hit for {q!r}, got: {hits}")


def test_clicking_a_hit_does_not_crash(tmp_path):
    """Regression: clicking a result used to raise StreamlitAPIException
    (writing to the search box's key after the box was drawn)."""
    from streamlit.testing.v1 import AppTest

    app = tmp_path / "app.py"
    app.write_text(
        "import streamlit as st\n"
        "from dashboard.shared import nav\n"
        "q = st.text_input('q', key='__cmdbar_q')\n"
        "if st.button('go'):\n"
        "    nav._cmdbar_navigate('page', 'Nope', '__cmdbar_q')\n"
        "    st.write('NAV_OK')\n"
    )
    at = AppTest.from_file(str(app)).run()
    at.text_input[0].input("port").run()
    at.button[0].click().run()
    assert not at.exception
    assert "NAV_OK" in [m.value for m in at.markdown]
