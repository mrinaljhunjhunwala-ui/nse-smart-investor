"""Paper Trades - NSE Smart Investor (multipage page; body verbatim from app.py).

FIXES applied in this revision
───────────────────────────────
P1  Auto-close now runs in a @st.fragment(run_every="60s") fragment so MIS
    positions are squared off at 15:15 even when the page is idle.
P2  MIS square-off reminder now shows 3:15 PM (was 3:20) to match
    _is_squareoff_time() in trade_utils.py.
P3  st.rerun() added after opening a trade so the new position appears
    immediately without a manual refresh.
P4  Account management bar no longer splits a raw HTML <div> across multiple
    st.markdown() calls — uses st.container() with inline CSS instead.
P5  Delete account now counts open positions and shows a warning before
    allowing deletion.
P6  Live-suggestion banner shows a "prices may be stale" caption when the
    60-second cache is serving values that don't match the current ticker
    selection.
P7  Reason/notes field key now includes _tk_key so it resets when the user
    picks a different stock (was "pt_reason", now f"pt_reason_{_tk_key}").
P8  Equity curve DataFrame sorted by "timestamp" before cumsum so the curve
    is chronologically correct.
P9  Setup grouping now strips common filler words and normalises casing so
    near-identical reasons fall in the same bucket.
P10 Open trade card truncates reason to 80 chars with a proper "…" suffix.
P11 _open_lp fallback to entry price now sets a _prices_stale flag and
    surfaces a visible caption instead of silently showing ₹0 P&L.
P12 Rename flow validates that the target name does not already exist,
    preventing silent account merging.
P13 Progress bar dot is clamped to 2–98% so it never overflows the bar at
    the extremes.

NEW  After opening a trade the stock selector and manual ticker field are
     reset via session_state so the form returns to the empty state.
NEW  MIS auto-square-off: a dedicated @st.fragment(run_every="60s") calls
     _auto_close_breached() every minute; combined with the existing
     _is_squareoff_time() logic in trade_utils this means MIS positions are
     force-closed at or within 60 seconds of 15:15 IST regardless of whether
     the user is interacting with the page.

FIX APPTEST  st.selectbox index=None replaced with explicit index lookup so
     Streamlit's headless AppTest runner does not raise
     'NewType object has no attribute replic'.
"""

import html
import os
import sys
import time
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import streamlit as st
import pandas as pd
import plotly.express as px
import plotly.graph_objects as go

from dashboard.shared.design import apply_design
from dashboard.shared.nav import render_sidebar
from dashboard.shared.cache import STOCK_SEARCH_MAP, _validate_ticker
from dashboard.shared.trade_utils import (
    _auto_close_breached,
    _net_closed_pnl,
    day_pnl,
    opened_label,
    _ensure_paper_db,
    _is_squareoff_time,
    _portfolio_live_prices,
    _render_autoclose_banner,
    load_trades_by_account,
    paper_account_type,
    paper_close_trade,
    paper_delete_account,
    paper_edit_trade,
    paper_list_accounts,
    paper_rename_account,
    reconcile_paper_exits,
    set_paper_account_type,
)
from dashboard.shared.chart_helpers import render_top_bar
from dashboard.shared.tokens import COLORS as _TK  # noqa: E402
from dashboard.shared.ui_components import empty_state, fmt_inr  # F5 + Indian-comma P&L

apply_design()
render_sidebar(current="Paper Trades")
render_top_bar()

# ─────────────────────────────────────────────────────────────────────────────
# Page header
# ─────────────────────────────────────────────────────────────────────────────
st.markdown('<h1 class="page-title-serif">Paper <em>Trading Simulator</em></h1>', unsafe_allow_html=True)

# The app has no login: without the PIN any visitor could open, close or delete these trades.
from dashboard.shared.pin_gate import require_pin as _require_pin  # noqa: E402
_require_pin("my_portfolio", "Paper Trades", guards="and change your practice trades")

st.markdown(
    "Practice trading **without real money**. Open virtual trades, track live P&L, "
    "and measure your decision quality over time. All prices are from live market data."
)

# ── Persistence status banner ──────────────────────────────────────────────
try:
    import trade_store as _pers_ts
    _pers = _pers_ts.validate_persistence()
    if _pers.get("ephemeral"):
        st.warning(
            "⚠️ **Your paper trades are stored on temporary disk and will RESET when the "
            "app redeploys** (typically every few days on Streamlit Cloud, or on any code "
            "update). That's why older trades disappear. **To keep full history permanently**, "
            "connect a Postgres database: add a "
            "`DATABASE_URL` in the app's Secrets. See `dashboard/DB_SETUP.md`. "
            "Until then, export your trades below to keep a copy.",
            icon="🗄️",
        )
    elif _pers.get("error"):
        st.error(f"🗄️ Persistence issue: {_pers['error']} — trades may not be saving. "
                 "Check your DATABASE_URL.")
    else:
        st.success(
            f"🗄️ Persistent storage active (**{_pers.get('backend','postgres')}**) — "
            "your trades, accounts and watchlist now survive redeploys.",
            icon="✅",
        )

except Exception as _pers_e:
    import logging; logging.getLogger("dashboard.paper_trades").warning("Persistence status banner failed: %s", _pers_e)

# Pre-fill ticker if navigated from Overview "Trade" button
if "pt_prefill_ticker" in st.session_state and st.session_state["pt_prefill_ticker"]:
    _pf_sym = st.session_state.pop("pt_prefill_ticker")
    _pf_clean = _pf_sym.replace(".NS", "")
    st.session_state["pt_manual_tk"] = _pf_clean
    st.info(f"📝 Pre-filled from Overview: **{_pf_clean}** — live price loading…")

_ensure_paper_db()

# ─────────────────────────────────────────────────────────────────────────────
# ACCOUNT MANAGEMENT BAR — FIX P4: no split raw HTML div
# ─────────────────────────────────────────────────────────────────────────────
_all_accounts = paper_list_accounts()
if "pt_account" not in st.session_state or st.session_state["pt_account"] not in _all_accounts:
    st.session_state["pt_account"] = "My Account" if "My Account" in _all_accounts else _all_accounts[0]

with st.container():
    # F1 audit -- accent + card bg now source from design.py tokens (--azure
    # rail, --surface bg) so a palette swap flows through in one place.
    st.markdown(
        '<style>.acct-bar{border-left:5px solid var(--azure);padding-left:14px;'
        'background:var(--surface);border-radius:10px;padding:12px 18px;margin-bottom:16px}</style>'
        '<div class="acct-bar"></div>',
        unsafe_allow_html=True,
    )
    _acc_c1, _acc_c2, _acc_c3, _acc_c4, _acc_c5 = st.columns([3, 1, 1, 1, 1])

    with _acc_c1:
        _selected_account = st.selectbox(
            "📂 Active Account",
            options=_all_accounts,
            index=_all_accounts.index(st.session_state["pt_account"]),
            key="pt_account_sel",
            label_visibility="collapsed",
        )
        st.session_state["pt_account"] = _selected_account
        _acc_type  = paper_account_type(_selected_account)
        _at_badge  = "🔆 INTRADAY (MIS)" if _acc_type == "MIS" else "📦 DELIVERY (CNC)"
        _at_col    = "var(--accent)"     if _acc_type == "MIS" else "var(--azure)"
        st.markdown(
            f'<span style="font-size:11px">📂 <b>{html.escape(_selected_account)}</b> '
            f'<span style="color:{_at_col};font-weight:700">· {_at_badge}</span></span>',
            unsafe_allow_html=True,
        )

    # FIX P13: "New account name" and "Rename to" never cleared after a
    # successful Create/Rename — st.rerun() alone doesn't reset
    # session_state, so the just-used text sat there afterward, same bug
    # already fixed for this page's stock search boxes above (see the
    # _pt_reset_form / _reset_form block near "NEW TRADE FORM"). Consumed
    # here, before either widget is instantiated below.
    if st.session_state.pop("_pt_acct_clear_pending", False):
        st.session_state["pt_new_acc_input"] = ""
        st.session_state["pt_rename_input"] = ""

    with _acc_c2:
        _new_acc_name = st.text_input(
            "New account name", value="", placeholder="New account…",
            label_visibility="collapsed", key="pt_new_acc_input",
        ).strip()
        _new_acc_type = st.radio(
            "Type", ["Delivery", "Intraday"], horizontal=True,
            label_visibility="collapsed", key="pt_new_acc_type",
        )

    with _acc_c3:
        st.write("")
        if st.button("➕ Create", key="pt_create_acc", use_container_width=True):
            if _new_acc_name and _new_acc_name not in _all_accounts:
                set_paper_account_type(
                    _new_acc_name,
                    "MIS" if _new_acc_type == "Intraday" else "CNC",
                )
                st.session_state["pt_account"] = _new_acc_name
                st.success(f"**{_new_acc_name}** ({_new_acc_type}) created.")
                st.session_state["_pt_acct_clear_pending"] = True
                st.rerun()
            elif _new_acc_name in _all_accounts:
                st.warning("Account already exists.")

    with _acc_c4:
        st.write("")
        _rename_to = st.text_input(
            "Rename to", value="", placeholder="Rename to…",
            label_visibility="collapsed", key="pt_rename_input",
        ).strip()

    with _acc_c5:
        st.write("")
        if st.button("✏️ Rename", key="pt_rename_acc", use_container_width=True):
            if not _rename_to:
                st.warning("Enter a new name first.")
            elif _rename_to == _selected_account:
                st.warning("New name is the same as the current name.")
            # FIX P12: prevent renaming onto an existing account (would silently merge histories)
            elif _rename_to in _all_accounts:
                st.error(
                    f"⚠️ **'{_rename_to}'** already exists. Renaming onto an existing account "
                    "would silently merge their trade histories. Choose a different name."
                )
            else:
                paper_rename_account(_selected_account, _rename_to)
                st.session_state["pt_account"] = _rename_to
                st.success(f"Renamed to **{_rename_to}**")
                st.session_state["_pt_acct_clear_pending"] = True
                st.rerun()


# Delete account — separate row
# FIX P5: count open positions before allowing deletion
if len(_all_accounts) > 1:
    with st.expander("🗑️ Danger Zone — Delete Account", expanded=False):
        # Check how many open trades this account has before surfacing the confirm box
        _del_open_count = 0
        try:
            _del_trades = load_trades_by_account(_selected_account)
            if not _del_trades.empty and "status" in _del_trades.columns:
                _del_open_count = int((_del_trades["status"] == "OPEN").sum())
        except Exception as _del_e:
            import logging; logging.getLogger("dashboard.paper_trades").warning("Could not count open positions for '%s': %s — proceeding without count", _selected_account, _del_e)

        if _del_open_count > 0:
            st.error(
                f"⚠️ Account **{_selected_account}** has **{_del_open_count} open "
                f"position{'s' if _del_open_count != 1 else ''}** with unrealised P&L. "
                "Deleting will permanently lose this data. Close the positions first, "
                "or proceed if you are sure."
            )
        else:
            st.warning(
                f"This will permanently delete **all trades** in account "
                f"**{_selected_account}**. This cannot be undone."
            )

        _del_confirm = st.checkbox(
            f"Yes, I want to delete account '{_selected_account}' and all its trades",
            key="pt_del_confirm",
        )
        if st.button(
            "🗑️ Delete Account", key="pt_delete_acc",
            disabled=not _del_confirm, type="secondary",
        ):
            paper_delete_account(_selected_account)
            _remaining = [a for a in _all_accounts if a != _selected_account]
            st.session_state["pt_account"] = _remaining[0] if _remaining else "My Account"
            st.success(f"Account **{_selected_account}** deleted.")
            st.rerun()

# ─────────────────────────────────────────────────────────────────────────────
# MIS square-off reminder — FIX P2: aligned to 3:15 PM (was 3:20)
# ─────────────────────────────────────────────────────────────────────────────
if paper_account_type(_selected_account) == "MIS":
    import datetime as _sqdt
    _ist_now    = _sqdt.datetime.now(_sqdt.timezone(_sqdt.timedelta(hours=5, minutes=30)))
    _is_weekday = _ist_now.weekday() < 5
    # FIX P2: use 15:15 to match _is_squareoff_time() in trade_utils
    _mins_to_squareoff = (15 * 60 + 15) - (_ist_now.hour * 60 + _ist_now.minute)
    if _is_weekday and 0 < _mins_to_squareoff <= 60:
        st.markdown(
            f'<div class="card-red pulse-red" style="margin:6px 0">'
            f'⏰ <b>Intraday square-off in {_mins_to_squareoff} min</b> (auto-close at 3:15 PM IST). '
            f'Close MIS positions now or they will be automatically squared off.</div>',
            unsafe_allow_html=True,
        )
    elif _is_weekday and _mins_to_squareoff <= 0:
        st.markdown(
            '<div class="card-red" style="margin:6px 0">'
            '⏰ <b>Past 3:15 PM — MIS square-off window active.</b> '
            'Any open intraday positions are being auto-closed.</div>',
            unsafe_allow_html=True,
        )
    else:
        st.markdown(
            '<div class="card-yellow" style="margin:6px 0">'
            '🔆 <b>Intraday (MIS) account</b> — positions are auto-squared at 3:15 PM IST '
            '(the app checks every 60 seconds while this page is open).</div>',
            unsafe_allow_html=True,
        )

st.markdown("---")

# ─────────────────────────────────────────────────────────────────────────────
# Live price + ATR suggestions (cached 60 s per ticker)
# ─────────────────────────────────────────────────────────────────────────────
@st.cache_data(ttl=60, show_spinner=False)
def _paper_trade_suggestions(ticker: str) -> dict:
    """
    Live price (Yahoo JSON API) + ATR-based SL/TP + RSI + trend.
    Returns dict: price, prev, chg, atr, sl, tp, rsi, trend, qty_suggest, error
    """
    import pandas as _pd2
    from utils.live_price import get_live_quote
    from data.fetcher import fetch_single

    result = {
        "price": None, "prev": None, "chg": 0.0,
        "atr": None, "sl": None, "tp": None,
        "rsi": None, "trend": "—", "qty_suggest": 1, "error": "",
    }
    try:
        q = get_live_quote(ticker)
        if not isinstance(q, dict) or not q.get("price"):
            # BUGFIX: this fires for a misspelled/nonexistent ticker just as
            # often as for a real outage, but the old wording ("all sources
            # failed... try again in 30s") only suggested the outage
            # explanation and never mentioned checking the spelling.
            result["error"] = (
                f"Couldn't find '{ticker.replace('.NS','')}' on NSE — check the "
                "spelling. If you're sure it's correct, this may be a "
                "temporary data outage; try again in 30s."
            )
            return result

        price = q["price"]
        prev  = q["prev_close"]
        chg   = q["chg_pct"]
        result.update({"price": price, "prev": prev, "chg": chg})

        df = fetch_single(ticker, period="3mo")
        df = df.dropna(subset=["Close"])
        if len(df) < 15:
            result["sl"]          = round(price * 0.97, 2)
            result["tp"]          = round(price * 1.06, 2)
            result["qty_suggest"] = max(1, int(10000 / price))
            return result

        # ATR (14)
        hi, lo, cl = df["High"], df["Low"], df["Close"]
        tr  = _pd2.concat(
            [hi - lo, (hi - cl.shift()).abs(), (lo - cl.shift()).abs()],
            axis=1,
        ).max(axis=1)
        atr = float(tr.rolling(14).mean().dropna().iloc[-1])
        result["atr"] = atr
        from trade_store import cap_buy_stop
        result["sl"]  = cap_buy_stop(price, max(0.01, round(price - 1.5 * atr, 2)))
        result["tp"]  = round(price + 3.0 * atr, 2)

        # RSI (14)
        delta = cl.diff()
        gain  = delta.clip(lower=0).rolling(14).mean()
        loss  = (-delta.clip(upper=0)).rolling(14).mean()
        result["rsi"] = float((100 - 100 / (1 + gain / loss)).dropna().iloc[-1])

        # Trend
        sma50  = float(cl.rolling(50).mean().iloc[-1])  if len(df) >= 50  else price
        sma200 = float(cl.rolling(200).mean().iloc[-1]) if len(df) >= 200 else price
        if price > sma50 > sma200:
            result["trend"] = "🟢 Uptrend (above SMA50 & SMA200)"
        elif price > sma50:
            result["trend"] = "🟡 Moderate (above SMA50)"
        elif price < sma50 < sma200:
            result["trend"] = "🔴 Downtrend (below SMA50 & SMA200)"
        else:
            result["trend"] = "🟡 Mixed — check chart"

        result["qty_suggest"] = max(1, int(10000 / price))

    except Exception as _exc:
        # BUGFIX: fetch_single() raises "ValueError: No data for X.NS. All
        # sources failed: [...]" for an unknown ticker — that raw exception
        # text was being shown verbatim via st.warning() below. The specific
        # "ticker not found" case now gets a plain message; anything else
        # keeps its original detail since it's a genuine, unexpected failure
        # worth being able to see.
        if isinstance(_exc, ValueError) and str(_exc).startswith("No data for"):
            result["error"] = (
                f"Couldn't find '{ticker.replace('.NS','')}' on NSE — "
                "check the spelling and try again."
            )
        else:
            result["error"] = str(_exc)
    return result


# ─────────────────────────────────────────────────────────────────────────────
# NEW TRADE FORM
# ─────────────────────────────────────────────────────────────────────────────
# FIX NEW: reset form state after a successful trade submission
_reset_form = st.session_state.pop("_pt_reset_form", False)

with st.expander("➕ Open a New Paper Trade", expanded=True):
    st.markdown(
        "**Select a stock** — the entry price, stop-loss, and target are auto-filled "
        "from live market data and ATR analysis. You can adjust them freely before submitting."
    )
    _search_opts = sorted(
        [f"{n}  ({s.replace('.NS','')})" for n, s in STOCK_SEARCH_MAP.items()]
    )
    _all_opts = ["— choose stock —"] + _search_opts

    # BUGFIX (root cause): index=/value= are silently IGNORED by Streamlit
    # once st.session_state already holds a value for that widget's key — they
    # only take effect on the very first render, before the key exists at all.
    # The previous _reset_form handling (computing _sel_index, passing
    # value="" if _reset_form else ...) therefore never actually cleared
    # either field after a trade opened; it only looked correct because the
    # very first render happens to have no prior session_state key yet. The
    # only way Streamlit honors a reset is overwriting session_state directly
    # BEFORE the widget below is created in this run — which is what this
    # block does.
    if _reset_form:
        st.session_state["pt_stock_sel"] = _all_opts[0]
        st.session_state["pt_manual_tk"] = ""

    # BUGFIX (user-reported): the dropdown and the manual ticker box were also
    # independent of each other — picking a dropdown stock left old text
    # sitting in the manual box (which silently took priority below in the
    # "Resolve ticker" logic), and typing a manual ticker left the dropdown
    # showing a stale company name. Neither cleared on its own. These
    # callbacks make using one field automatically clear the other; the
    # "✖ Clear" button reuses the _reset_form mechanism above to clear both.
    def _pt_on_dropdown_change():
        if st.session_state.get("pt_stock_sel", _all_opts[0]) != _all_opts[0]:
            st.session_state["pt_manual_tk"] = ""

    def _pt_on_manual_change():
        if st.session_state.get("pt_manual_tk", "").strip():
            st.session_state["pt_stock_sel"] = _all_opts[0]

    _fc1, _fc2, _fc3 = st.columns([3, 2, 1])
    with _fc1:
        # NOTE: no index= needed — on first-ever render (no session_state key
        # yet) Streamlit defaults a selectbox to index 0 anyway, which is the
        # placeholder we want; on every later render session_state already
        # holds the live value and fully governs what's displayed.
        _form_sel = st.selectbox(
            "Search by company name",
            _all_opts,
            key="pt_stock_sel",
            on_change=_pt_on_dropdown_change,
        )

    with _fc2:
        _form_manual = st.text_input(
            "Or type NSE ticker directly",
            key="pt_manual_tk",
            placeholder="e.g. INFY",
            on_change=_pt_on_manual_change,
        ).strip().upper()

    with _fc3:
        st.write("")
        st.write("")
        # Reuses _pt_reset_form (handled at the top of this block, before the
        # widgets above were created) rather than writing pt_stock_sel /
        # pt_manual_tk directly here, which would raise "cannot be modified
        # after the widget ... is instantiated" since both already rendered
        # above in this same run.
        if st.button("✖ Clear", key="pt_clear_search", use_container_width=True):
            st.session_state["_pt_reset_form"] = True
            st.rerun()

    _pf_clean, _pf_err = _validate_ticker(_form_manual)
    if _pf_err:
        st.error(f"⚠️ {_pf_err}")

    # Resolve ticker
    _form_ticker = ""
    if _pf_clean and not _pf_err:
        _form_ticker = _pf_clean + ".NS"
    elif _form_sel != "— choose stock —":
        _raw = _form_sel.rsplit("(", 1)[-1].rstrip(")")
        _form_ticker = _raw + ".NS" if not _raw.endswith(".NS") else _raw

    # Fetch live data
    _sugg = {
        "price": None, "sl": None, "tp": None, "qty_suggest": 10,
        "atr": None, "rsi": None, "trend": "—", "chg": 0.0, "error": "",
    }
    if _form_ticker:
        with st.spinner(f"Fetching live price & ATR for {_form_ticker.replace('.NS','')}…"):
            _sugg = _paper_trade_suggestions(_form_ticker)

    # Suggestion banner
    if _form_ticker and _sugg["price"]:
        _p       = _sugg["price"]
        _sugg["chg"] = _sugg.get("chg") or 0.0
        _atr     = _sugg["atr"]
        _rsi     = _sugg["rsi"]
        _atr_str = f"₹{_atr:.2f}" if _atr else "—"
        _rsi_str = f"{_rsi:.0f}"  if _rsi else "—"
        _rsi_label = (
            "🔴 Overbought — watch for pullback" if (_rsi and _rsi > 70) else
            "🟢 Oversold — bounce candidate"     if (_rsi and _rsi < 30) else
            "🟡 Neutral momentum"                if _rsi else ""
        )
        st.markdown(
            f'<div style="background:var(--surface);padding:12px 18px;border-radius:10px;'
            f'border-left:5px solid var(--azure);margin:8px 0">'
            f'<b style="font-size:18px">₹{_p:,.2f}</b>'
            f'<span style="color:{"var(--bull)" if _sugg["chg"]>=0 else "var(--bear)"};margin-left:10px">'
            f'{"▲" if _sugg["chg"]>=0 else "▼"} {abs(_sugg["chg"]):.2f}% today</span>'
            f'<br><span style="font-size:12px;color:var(--ink-mid)">'
            f'ATR(14): {_atr_str} &nbsp;|&nbsp; RSI: {_rsi_str} {_rsi_label}'
            f' &nbsp;|&nbsp; Trend: {_sugg["trend"]}</span>'
            f'</div>',
            unsafe_allow_html=True,
        )
    elif _form_ticker and _sugg["error"]:
        st.warning(f"⚠️ {_sugg['error']}")

    # Input fields — keyed by ticker so they reset when stock changes
    _tk_key    = _form_ticker or "none"
    _def_price = _sugg["price"] or 100.0
    # Hand trades: no target, and the stop shown is the one that is saved. trade_store.cap_buy_stop raises a
    # wider stop to MAX_BUY_STOP_PCT below the entry (owner, 1 Jan 2027), so the form never shows more than it saves.
    from trade_store import MAX_BUY_STOP_PCT, cap_buy_stop
    import trading.watchlist_at_open as _wao_f
    if not hasattr(_wao_f, "hold_stop"):     # an in-place redeploy can keep the old module
        import importlib as _il_f
        _wao_f = _il_f.reload(_wao_f)
    _def_sl    = cap_buy_stop(_def_price, _wao_f.hold_stop(_def_price))
    _def_qty   = _sugg["qty_suggest"] or 10

    _pa, _pb, _pc, _pd = st.columns(4)
    _form_qty   = _pa.number_input(
        "Quantity (shares)", 1, 1_000_000, _def_qty,
        key=f"pt_qty_{_tk_key}",
    )
    _form_limit = _pb.number_input(
        "Your price (₹) — optional", 0.01, 1e7, None,
        key=f"pt_price_{_tk_key}", format="%.2f",
        help="The most you'll pay: nothing is bought until the stock is at this price or lower. "
             "Empty = buy at the current price.",
    )
    _form_price = float(_form_limit or _def_price)
    _form_sl    = _pc.number_input(
        f"Stop-Loss (₹) — at most {MAX_BUY_STOP_PCT:.0f}% below entry", 0.01, 1e7, float(_def_sl),
        key=f"pt_sl_{_tk_key}", format="%.2f",
        help=f"Starts {MAX_BUY_STOP_PCT:.0f}% below the live price. You can type a closer stop; a wider one is "
             f"raised to {MAX_BUY_STOP_PCT:.0f}%.",
    )
    _form_tp    = _pd.number_input(
        "Target (₹) — optional", 0.0, 1e7, 0.0,
        key=f"pt_tp_{_tk_key}", format="%.2f",
        help="0 = no target: hold while the score stays strong. Type a price to sell there.",
    )

    # Live risk summary (no R:R gate since the 17 Dec hold-till-fade rule)
    _save_sl = cap_buy_stop(_form_price, _form_sl)
    if _save_sl != _form_sl and _form_sl < _form_price:
        st.caption(f"Your stop is more than {MAX_BUY_STOP_PCT:.0f}% below the entry, so it will be saved at "
                   f"₹{_save_sl:,.2f}.")
    if _form_price > 0 and _form_sl < _form_price:
        _risk_ps  = _form_price - _save_sl
        st.markdown(
            f'<div style="background:var(--sunken);padding:10px 16px;border-radius:8px;margin:8px 0">'
            f'Risk/share: <b style="color:var(--bear)">₹{_risk_ps:.2f}</b> '
            f'({_risk_ps / _form_price * 100:.1f}% below entry) &nbsp;|&nbsp; '
            f'Max loss: <b style="color:var(--bear)">₹{_risk_ps * _form_qty:,.0f}</b><br>'
            '<span style="font-size:12px;color:var(--ink-mid)">'
            'Sells at the stop. Otherwise hold while the score stays strong.</span>'
            f'</div>',
            unsafe_allow_html=True,
        )

    # FIX P7: key includes _tk_key so reason resets when ticker changes
    _form_reason = st.text_input(
        "Reason / notes (optional)",
        key=f"pt_reason_{_tk_key}",
        placeholder="e.g. RSI oversold bounce at SMA50 support — score 72",
    )

    if st.session_state.get("pt_flash"):
        st.success(st.session_state.pop("pt_flash"), icon="✅")

    if st.button("🟢 Open Paper Trade", type="primary", key="pt_submit"):
        if not _form_ticker:
            st.error("Please select a stock first.")
        elif _form_sl >= _form_price:
            st.error("Stop-loss must be BELOW entry price.")
        elif _form_tp and _form_tp <= _form_price:
            st.error("Target must be ABOVE entry price (or 0 for no target).")
        else:
            from trading import limit_orders as _lo
            _acct = st.session_state.get("pt_account", "My Account")
            _nm = _form_ticker.replace(".NS", "")
            try:
                _res = _lo.submit(
                    _form_ticker, int(_form_qty), _acct, _form_limit,
                    lambda p: (cap_buy_stop(p, _form_sl), _form_tp or None),
                    reason=_form_reason, ref=_sugg["price"])
            except ValueError as e:
                st.error(f"Order not placed: {e}")
                st.stop()
            st.session_state["pt_flash"] = (
                f"Bought {int(_form_qty)} × {_nm} @ ₹{_res['price']:,.2f} in **{_acct}**."
                if _res["status"] == "filled" else
                f"Waiting order: {int(_form_qty)} × {_nm} buys only at ₹{_res['price']:,.2f} or lower on "
                f"{_res['day']:%d %b}. Not bought yet.")
            # FIX MKT7: was a blanket st.cache_data.clear() (x7 sites in this
            # file) — wiped every other page's cached data too (Top Picks,
            # watchlist scans, etc.). trade_store.py has no @st.cache_data of
            # its own (trades are read fresh from the DB every rerun already),
            # so _paper_trade_suggestions (this file's one cached function,
            # defined above) is the only thing that actually needs clearing.
            _paper_trade_suggestions.clear()
            # FIX NEW: signal form reset, FIX P3: rerun so new trade appears immediately
            st.session_state["_pt_reset_form"] = True
            st.rerun()

st.markdown("---")

# ─────────────────────────────────────────────────────────────────────────────
# Load trades for current account
# ─────────────────────────────────────────────────────────────────────────────
_hcol, _tcol, _rcol = st.columns([4, 2, 1])
with _hcol:
    st.markdown(f"#### 📂 {st.session_state.get('pt_account', 'My Account')}")
with _tcol:
    _pt_autoclose = st.toggle(
        "🤖 Auto-close SL/TP",
        value=st.session_state.get("auto_close_on", False),
        key="pt_autoclose_toggle",
        help=(
            "Checks every 60 seconds (while this page is open) and automatically closes "
            "positions that have hit their stop-loss or target — during market hours only. "
            "MIS (intraday) positions are also force-closed at 3:15 PM IST."
        ),
    )
    st.session_state["auto_close_on"] = _pt_autoclose
with _rcol:
    st.write("")
    if st.button("🔄 Refresh", key="paper_refresh"):
        _paper_trade_suggestions.clear()
        st.rerun()

# ─────────────────────────────────────────────────────────────────────────────
# FIX P1 + NEW MIS auto-square-off:
# Run auto-close in a fragment that polls every 60 seconds so it fires at or
# within 60 seconds of 15:15 IST even when the page is idle.
# ─────────────────────────────────────────────────────────────────────────────
@st.fragment(run_every="60s")
def _autoclose_fragment():
    """Polls every 60 s while the page is open. Closes SL/TP breaches and
    MIS positions at square-off time without requiring user interaction."""
    if not st.session_state.get("auto_close_on", False):
        return
    _pt_closed = _auto_close_breached(
        account=st.session_state.get("pt_account", "My Account")
    )
    if _pt_closed:
        _render_autoclose_banner(_pt_closed)
        _paper_trade_suggestions.clear()
        st.rerun()

_autoclose_fragment()

# Catch-up: close trades whose own SL / TP was hit on a past daily bar while the
# app wasn't watching (live auto-close only sees the current price). Throttled
# to once per account per 10 minutes; independent of the live toggle above.
_pt_acct_now = st.session_state.get("pt_account", "My Account")
_rc_key = f"pt_reconciled_at:{_pt_acct_now}"
if time.time() - float(st.session_state.get(_rc_key, 0) or 0) > 600:
    st.session_state[_rc_key] = time.time()
    import importlib as _il_rc
    import trading.watchlist_at_open as _wao_rc
    if not hasattr(_wao_rc, "fade_exits"):     # an in-place redeploy can keep the old module
        _wao_rc = _il_rc.reload(_wao_rc)
    if _wao_rc.process_orders()["filled"]:      # watchlist orders whose open has now happened
        load_trades_by_account.clear()
    _caught = reconcile_paper_exits(account=_pt_acct_now)
    # After the stop catch-up: App picks under the hold-till-fade rule (17 Dec 2026) sold
    # when the score fades or the trend turns down. Only acts while the market is shut.
    _caught += [dict(c, ticker=c["ticker"].replace(".NS", "")) for c in _wao_rc.fade_exits()
                if c.get("account") == _pt_acct_now]
    if _caught:
        _paper_trade_suggestions.clear()
        st.info(
            f"📒 Recorded {len(_caught)} exit(s) that happened while the app wasn't open: "
            + " · ".join(
                f"{c['ticker']} @ ₹{c['exit']:,.2f} on {c['date']:%d %b} ({c['reason'].split(' (')[0]})"
                for c in _caught
            ),
            icon="📒",
        )

trades = load_trades_by_account(_pt_acct_now)

from trading import limit_orders as _lim  # noqa: E402
from trading.limit_orders import market_open as _lim_open, now_ist as _lim_now  # noqa: E402
from utils.live_price import recent_enough  # noqa: E402
from trading.watchlist_at_open import fill_day_of as _fill_day_of, pending_orders as _pending_orders  # noqa: E402

if time.time() - float(st.session_state.get("pt_limits_at", 0) or 0) > 60:
    st.session_state["pt_limits_at"] = time.time()
    if _lim.process()["filled"]:
        load_trades_by_account.clear()
for _o in _lim.pending(_pt_acct_now):
    _oc1, _oc2 = st.columns([5, 1])
    _oc1.caption(f"⏳ Waiting: {html.escape(str(_o['ticker']).replace('.NS', ''))} ×{_o['qty']}, buys only at "
                 f"₹{_o['limit']:,.2f} or lower on {_o['day']}. Not bought yet.")
    if _oc2.button("Cancel", key=f"pt_cancel_{_o['id']}"):
        _lim.cancel(_o["id"])
        st.rerun()
for _o in _lim.lapsed(_pt_acct_now)[-3:]:
    st.caption(f"✖️ Not bought: {html.escape(str(_o['ticker']).replace('.NS', ''))} on {_o['day']}, "
               f"{_o['why']}.")
_waiting = _pending_orders(_pt_acct_now)
if _waiting:
    st.caption("🌅 Waiting for the open: " + " · ".join(
        f"{html.escape(str(o['ticker']).replace('.NS', ''))} ×{o['qty']} on {_fill_day_of(o['logged_date']):%d %b}"
        for o in _waiting) + ". Watchlist orders fill at that day's 09:15 opening price.")

if trades.empty:
    # F5 empty-state kit -- see dashboard/shared/ui_components.py.
    st.markdown(
        empty_state(
            title="No paper trades yet",
            hint="Open your first virtual trade using the form above. "
                 "P&L, R:R and win rate will populate here as trades close.",
            icon="📝",
        ),
        unsafe_allow_html=True,
    )
else:
    open_t     = trades[trades["status"] == "OPEN"]    if "status" in trades.columns else pd.DataFrame()
    closed_t   = trades[trades["status"] == "CLOSED"]  if "status" in trades.columns else pd.DataFrame()
    stopped_t  = trades[trades["status"] == "STOPPED"] if "status" in trades.columns else pd.DataFrame()
    all_closed = pd.concat([closed_t, stopped_t], ignore_index=True)

    # Fetch live prices for open positions
    _open_syms = tuple(open_t["ticker"].tolist()) if not open_t.empty else ()
    _open_lp   = _portfolio_live_prices(_open_syms) if _open_syms else {}

    # FIX P11: track whether any live prices are missing
    _prices_stale = False

    # Aggregate account-level P&L
    _pt_deployed   = 0.0
    _pt_unrealised = 0.0
    _pt_today_pnl  = 0.0
    for _, _orow in open_t.iterrows():
        _o_ep  = float(_orow.get("price",    0) or 0)
        _o_qty = int(  _orow.get("quantity", 0) or 0)
        _o_lp  = _open_lp.get(str(_orow["ticker"]), {})
        _o_cur = None if _o_lp.get("eod") else _o_lp.get("price")
        if _o_cur is None:
            _prices_stale = True
            _o_cur = _o_ep          # fallback to entry — flagged below
        _o_prv = _o_lp.get("prev", _o_cur)
        _pt_deployed   += _o_ep  * _o_qty
        _pt_unrealised += (_o_cur - _o_ep) * _o_qty
        _pt_today_pnl  += day_pnl(_o_ep, _o_cur, _o_prv, _o_qty, str(_orow.get("timestamp", "")))

    # FIX COST-MODEL (audit #23): realised P&L was gross of every charge.
    # Charges are estimated per closed trade with trading.costs (delivery or
    # intraday rates by account type); the stored pnl stays gross.
    from trading.costs import (
        DELIVERY as _DELIV, INTRADAY as _INTRA, charges_for_trades as _charges_for,
    )
    _pt_product  = _INTRA if paper_account_type(st.session_state.get("pt_account", "")) == "MIS" else _DELIV
    _pt_realised = 0.0
    _pt_charges  = 0.0
    _wins_cnt    = 0
    if not all_closed.empty and "pnl" in all_closed.columns:
        all_closed = all_closed.copy()
        all_closed["charges"] = _charges_for(all_closed, _pt_product)
        _all_cl_pnl  = pd.to_numeric(all_closed["pnl"], errors="coerce")
        _all_cl_net  = _all_cl_pnl - all_closed["charges"]
        _pt_charges  = float(all_closed["charges"].sum())
        _pt_realised = float(_all_cl_net.sum())
        _wins_cnt    = int((_all_cl_net > 0).sum())

    _pt_unr_pct = (_pt_unrealised / _pt_deployed * 100) if _pt_deployed > 0 else 0

    # FIX P11: show stale-price notice prominently
    if _prices_stale:
        st.caption(
            "⚠️ Live prices are temporarily unavailable for one or more positions. "
            "Unrealised P&L and today's change shown as ₹0 for those positions until prices recover."
        )

    # Account Dashboard Card
    _ac_name = st.session_state.get("pt_account", "My Account")
    _ur_col  = "var(--bull)" if _pt_unrealised >= 0 else "var(--bear)"
    _re_col  = "var(--bull)" if _pt_realised   >= 0 else "var(--bear)"
    _td_col  = "var(--bull)" if _pt_today_pnl  >= 0 else "var(--bear)"
    _ur_arr  = "▲" if _pt_unrealised >= 0 else "▼"
    _re_arr  = "▲" if _pt_realised   >= 0 else "▼"
    _td_arr  = "▲" if _pt_today_pnl  >= 0 else "▼"
    _n_open   = len(open_t)
    _n_closed = len(all_closed)

    st.markdown(
        f'<div style="background:var(--surface);border-radius:12px;padding:18px 22px;'
        f'margin-bottom:16px;border-left:5px solid var(--azure)">'
        f'<div style="font-size:11px;color:var(--azure);text-transform:uppercase;'
        f'letter-spacing:1.5px;margin-bottom:12px">📂 {_ac_name}</div>'
        f'<div style="display:flex;gap:20px;flex-wrap:wrap;align-items:flex-end">'

        f'<div style="flex:1;min-width:130px">'
        f'<div class="t-label" style="margin-bottom:3px">Today\'s P&amp;L</div>'
        f'<div style="font-size:22px;font-weight:700;color:{_td_col}">{_td_arr} ₹{fmt_inr(abs(_pt_today_pnl))}'
        + (" <span style='font-size:10px;color:var(--dim)'>·stale</span>" if _prices_stale else "") +
        f'</div></div>'

        f'<div style="flex:1;min-width:130px">'
        f'<div class="t-label" style="margin-bottom:3px">Unrealised P&amp;L</div>'
        f'<div style="font-size:22px;font-weight:700;color:{_ur_col}">{_ur_arr} ₹{fmt_inr(abs(_pt_unrealised))} '
        f'<span style="font-size:13px">({_pt_unr_pct:+.1f}%)</span></div>'
        f'</div>'

        f'<div style="flex:1;min-width:130px">'
        f'<div class="t-label" style="margin-bottom:3px">'
        f'Realised P&amp;L · net &nbsp;<span style="color:var(--dim)">({_wins_cnt}/{_n_closed} won)</span></div>'
        f'<div style="font-size:22px;font-weight:700;color:{_re_col}">{_re_arr} ₹{fmt_inr(abs(_pt_realised))}</div>'
        f'<div style="font-size:10px;color:var(--dim)">after est. charges ₹{fmt_inr(_pt_charges)}</div>'
        f'</div>'

        f'<div style="flex:1;min-width:130px">'
        f'<div class="t-label" style="margin-bottom:3px">Deployed Capital</div>'
        f'<div style="font-size:22px;font-weight:700;color:var(--ink)">₹{fmt_inr(_pt_deployed)}</div>'
        f'</div>'

        f'<div style="flex:1;min-width:130px">'
        f'<div class="t-label" style="margin-bottom:3px">Positions</div>'
        f'<div style="font-size:20px;font-weight:700">'
        f'<span style="color:var(--bull)">{_n_open}</span> open &nbsp; '
        f'<span style="color:var(--ink-mid);font-size:16px">{_n_closed} closed</span></div>'
        f'</div>'
        f'</div></div>',
        unsafe_allow_html=True,
    )

    # Owner, 10 Dec 2026: the app's own picks vs hand-picked trades, scored apart.
    import importlib as _il
    import trading.watchlist_at_open as _wao
    if not hasattr(_wao, "LABEL_NEW_RULE"):   # a deploy can leave the old module in memory (10 Dec)
        _wao = _il.reload(_wao)
    _source_split = _wao.source_split
    _cur = {k: v.get("price") for k, v in _open_lp.items() if v.get("price") is not None}
    _split = _source_split(trades, _cur)
    if len(_split) > 1:
        def _fmt_split(lbl, s):
            avg = "n/a" if s["avg_pct"] is None else f"{s['avg_pct']:+.1f}% avg per trade"
            return f"**{lbl}:** {s['n']} trades, {s['wins']} of {s['closed']} closed won, {avg}"
        st.markdown(" &nbsp;·&nbsp; ".join(_fmt_split(k, v) for k, v in _split.items()))
        st.caption("App picks = bought automatically from Tomorrow's Watchlist. From 17 Dec they follow the "
                   "new rule: " + _wao.NEW_RULE_PLAN + " Older App picks keep their old stop and target "
                   "and wind down. Open trades use today's price.")

    st.markdown("---")

    # ─────────────────────────────────────────────────────────────────────
    # OPEN POSITIONS
    # ─────────────────────────────────────────────────────────────────────
    if not open_t.empty:
        st.markdown(
            '<div class="t-h2" style="margin:14px 0 6px 0">'
            '📌 Open Positions</div>',
            unsafe_allow_html=True,
        )

        for _, _row in open_t.iterrows():
            _tk   = _row["ticker"]
            _ep   = float(_row["price"])
            _qty  = int(_row["quantity"])
            # No stored level means none was set: never invent one (it drove badges and got saved).
            _sl   = float(_row["sl"]) if _row.get("sl") else None
            _tp   = float(_row["tp"]) if _row.get("tp") else None
            _lp   = _open_lp.get(_tk, {})
            # An end-of-day quote (suspended stock: days-old price) is not live.
            _has_live = bool(_lp.get("price")) and not _lp.get("eod")
            if _has_live and _lim_open(_lim_now()) and not recent_enough(_lp):
                _has_live = False   # in market hours, never close on an old price
            # No live price: P&L shows flat at entry, but no badge or close button uses it.
            _cur  = float(_lp["price"]) if _has_live else _ep
            _prv  = _lp.get("prev",  _cur) if _has_live else _cur
            _unr      = (_cur - _ep) * _qty
            _unr_pct  = (_cur / _ep - 1) * 100 if _ep > 0 else 0
            _today_pnl = day_pnl(_ep, _cur, _prv, _qty, str(_row.get("timestamp", "")))
            _tid      = int(_row["id"])

            if not _has_live:
                _st_badge, _st_bdr = "⏸ Price unavailable", "var(--dim)"
            elif _tp and _cur >= _tp:
                _st_badge, _st_bdr = "🎯 TARGET HIT",     "var(--bull)"
            elif _sl and _cur <= _sl:
                _st_badge, _st_bdr = "🚨 STOP BREACHED",  "var(--bear)"
            elif _unr >= 0:
                _st_badge, _st_bdr = "🟢 In Profit",      "var(--bull)"
            else:
                _st_badge, _st_bdr = "🔴 In Loss",        "var(--bear)"

            _unr_c   = "var(--bull)" if _unr       >= 0 else "var(--bear)"
            _td_c    = "var(--bull)" if _today_pnl >= 0 else "var(--bear)"
            _ltp_chg = (_cur / _prv - 1) * 100 if _prv > 0 else 0
            _ltp_c   = "var(--bull)" if _ltp_chg  >= 0 else "var(--bear)"
            _ltp_arr = "▲" if _ltp_chg >= 0 else "▼"

            # Progress bar — FIX P13: clamp dot position to 2–98%. Needs both levels.
            _rng      = max((_tp or 0) - (_sl or 0), 0.01)
            _ep_pct   = min(100, max(0,   (_ep  - (_sl or 0)) / _rng * 100))
            _cur_pct  = min(100, max(0,   (_cur - (_sl or 0)) / _rng * 100))
            _dot_pct  = min(98,  max(2,   _cur_pct))   # FIX P13
            _bar_c    = "var(--bull)" if _cur >= _ep else "var(--bear)"
            _fill_left  = min(_ep_pct, _cur_pct)
            _fill_width = abs(_cur_pct - _ep_pct)

            # FIX P10: ellipsis on truncated reason
            _opened = html.escape(opened_label(_row.get("timestamp"), str(_row.get("strategy") or "")))
            _reason_txt = str(_row.get("reason") or "")
            _reason_disp = (_reason_txt[:80] + "…") if len(_reason_txt) > 80 else _reason_txt

            st.markdown(
                f'<div style="background:var(--surface);border-left:5px solid {_st_bdr};'
                f'border-radius:10px;padding:13px 16px;margin-bottom:6px">'
                f'<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px">'
                f'<div>'
                f'<span style="font-size:17px;font-weight:700;color:var(--ink)">{_tk.replace(".NS","")}</span>'
                f'&nbsp;<span style="font-size:11px;color:{_st_bdr};font-weight:600">{_st_badge}</span>'
                f'<span style="font-size:11px;color:var(--dim);margin-left:8px">{_qty} shares</span>'
                f'<div style="font-size:15px;color:var(--ink);margin-top:4px">'
                f'{"🔴 Live" if _has_live else "⏸ Stale"} <b>₹{_cur:,.2f}</b> '
                f'<span style="color:{_ltp_c};font-size:12px;font-weight:600">{_ltp_arr}{abs(_ltp_chg):.2f}%</span>'
                f'<span style="font-size:11px;color:var(--dim);margin-left:8px">vs entry ₹{_ep:,.2f}</span>'
                f'</div></div>'
                f'<div style="text-align:right">'
                f'<div style="font-size:17px;font-weight:700;color:{_unr_c}">₹{_unr:+,.0f} ({_unr_pct:+.1f}%)</div>'
                f'<div style="font-size:11px;color:{_td_c}">Today ₹{_today_pnl:+,.0f}</div>'
                f'</div></div>'
                # Progress bar (only when both a stop and a target are set)
                + ((
                    f'<div style="margin-bottom:6px">'
                    f'<div style="display:flex;justify-content:space-between;font-size:11px;color:var(--dim);margin-bottom:3px">'
                    f'<span>SL ₹{_sl:,.2f}</span>'
                    f'<span>Entry ₹{_ep:,.2f}</span>'
                    f'<span>Now ₹{_cur:,.2f}</span>'
                    f'<span>Target ₹{_tp:,.2f}</span>'
                    f'</div>'
                    f'<div style="width:100%;height:8px;background:var(--hairline);border-radius:4px;position:relative;overflow:visible">'
                    f'<div style="position:absolute;left:{_ep_pct:.0f}%;top:-3px;width:2px;height:14px;background:var(--dim);border-radius:1px"></div>'
                    f'<div style="position:absolute;left:{_fill_left:.0f}%;width:{_fill_width:.0f}%;height:100%;background:{_bar_c};border-radius:4px;opacity:0.7"></div>'
                    # FIX P13: dot clamped to 2–98%
                    f'<div style="position:absolute;left:{_dot_pct:.0f}%;top:-4px;transform:translateX(-50%);'
                    f'width:16px;height:16px;background:{_bar_c};border-radius:50%;border:2px solid var(--ink)"></div>'
                    f'</div></div>'
                ) if (_sl and _tp) else (
                    f'<div style="font-size:11px;color:var(--dim);margin-bottom:6px">'
                    f'{"no stop" if not _sl else f"SL ₹{_sl:,.2f}"} · '
                    f'{"no target" if not _tp else f"Target ₹{_tp:,.2f}"}</div>'
                ))
                + f'<div style="font-size:11px;color:var(--dim);margin-top:4px">🕒 {_opened}</div>'
                + (f'<div style="font-size:11px;color:var(--dim);margin-top:4px">📝 {_reason_disp}</div>'
                   if _reason_disp else "")
                + "</div>",
                unsafe_allow_html=True,
            )

            # Action buttons
            _cb1, _cb2, _cb3 = st.columns(3)
            _no_px = "No live price right now: nothing to close at."
            if _cb1.button(f"❌ Close @ ₹{_cur:,.2f}" if _has_live else "❌ Close @ live price",
                           key=f"cl_live_{_tid}", use_container_width=True,
                           disabled=not _has_live, help=None if _has_live else _no_px):
                paper_close_trade(_tid, _cur, "Closed at live price")
                _paper_trade_suggestions.clear(); st.rerun()
            # Close at a level only once the live price has actually crossed it.
            _sl_hit = bool(_has_live and _sl and _cur <= _sl)
            _tp_hit = bool(_has_live and _tp and _cur >= _tp)
            if _sl and _cb2.button(f"🔴 Close @ SL ₹{_sl:,.2f}", key=f"cl_sl_{_tid}",
                                   use_container_width=True, disabled=not _sl_hit,
                                   help=None if _sl_hit else "Enabled once the live price is at or below the stop."):
                paper_close_trade(_tid, _sl, "Stop-loss triggered")
                _paper_trade_suggestions.clear(); st.rerun()
            if _tp and _cb3.button(f"🎯 Close @ Target ₹{_tp:,.2f}", key=f"cl_tp_{_tid}",
                                   use_container_width=True, disabled=not _tp_hit,
                                   help=None if _tp_hit else "Enabled once the live price is at or above the target."):
                paper_close_trade(_tid, _tp, "Target reached")
                _paper_trade_suggestions.clear(); st.rerun()

            with st.expander("✏️ Edit Stop-Loss / Target"):
                _ne1, _ne2 = st.columns(2)
                _nsl = _ne1.number_input(
                    "New Stop-Loss (₹)", min_value=0.01, value=_sl,
                    step=0.05, format="%.2f", key=f"esl_{_tid}",
                    help="Price at which the position is stopped out.",
                )
                _ntp = _ne2.number_input(
                    "New Target (₹)", min_value=0.01, value=_tp,
                    step=0.05, format="%.2f", key=f"etp_{_tid}",
                    help="Upper price level that closes this paper trade.",
                )
                _new_rr = ((_ntp - _ep) / (_ep - _nsl)) if (_nsl and _ntp and (_ep - _nsl) > 0.01) else 0
                st.caption(
                    f"Entry ₹{_ep:,.2f} · Risk ₹{max(_ep - (_nsl or 0), 0):,.2f}/sh · "
                    f"Reward ₹{max((_ntp or 0) - _ep, 0):,.2f}/sh · R:R {_new_rr:.2f}x"
                    if _new_rr else
                    f"Entry ₹{_ep:,.2f} — set SL below and target above entry."
                )
                if st.button("💾 Save changes", key=f"esv_{_tid}",
                             type="primary", use_container_width=True):
                    if _nsl and _ntp and _nsl >= _ntp:
                        st.error("Stop-loss must be below the target. Nothing saved.")
                    else:
                        paper_edit_trade(_tid, sl=_nsl, tp=_ntp)
                        st.toast("Updated stop / target", icon="✅")
                        _paper_trade_suggestions.clear(); st.rerun()

        st.markdown("---")

    # ─────────────────────────────────────────────────────────────────────
    # CLOSED TRADE HISTORY
    # ─────────────────────────────────────────────────────────────────────
    if not all_closed.empty:
        _cl_disp = all_closed[
            [c for c in ["id", "ticker", "price", "quantity", "sl", "tp",
                          "exit_price", "exit_reason", "pnl", "charges", "pnl_pct",
                          "status", "timestamp", "exit_time"]
             if c in all_closed.columns]
        ].copy()
        if "pnl" in _cl_disp.columns:
            _cl_disp["pnl"] = pd.to_numeric(_cl_disp["pnl"], errors="coerce")
        # Newest exit first: rows came back in entry order, so a trade opened
        # weeks ago and closed today sat at the bottom looking like it was missing.
        # format="ISO8601": stamps with and without microseconds mix here; inferring one format
        # turned the other kind into NaT and sank those trades to the bottom (Dec 2026).
        _sort_key = _cl_disp["exit_time"] if "exit_time" in _cl_disp.columns else _cl_disp["timestamp"]
        _cl_disp = _cl_disp.assign(_sk=pd.to_datetime(_sort_key, errors="coerce", format="ISO8601")) \
                           .sort_values("_sk", ascending=False, na_position="last").drop(columns="_sk")

        # Excel-style grid (owner, Dec 2026): a filter dropdown per column above the table;
        # click a column header to sort it, like Excel.
        def _num_col(name):
            return pd.to_numeric(_cl_disp.get(name), errors="coerce")

        def _when(name):
            return pd.to_datetime(_cl_disp.get(name), errors="coerce", format="ISO8601")

        _grid = pd.DataFrame({
            "Stock": _cl_disp["ticker"].astype(str).str.replace(".NS", "", regex=False),
            "Entry ₹": _num_col("price"),
            "Qty": _num_col("quantity"),
            "SL ₹": _num_col("sl"),
            "TP ₹": _num_col("tp"),
            "Exit ₹": _num_col("exit_price"),
            "Exit reason": _cl_disp["exit_reason"].fillna("").astype(str),
            "P&L ₹ (gross)": _num_col("pnl"),
            "Charges ₹ (est.)": _num_col("charges"),
            "Net ₹": _num_col("pnl") - _num_col("charges").fillna(0),
            "P&L %": _num_col("pnl_pct"),
            "Opened": _when("timestamp"),
            "Closed": _when("exit_time"),
        })
        _grid["Result"] = _grid["Net ₹"].map(lambda v: "Profit" if v > 0 else "Loss" if v < 0 else "Flat")
        _grid["Opened month"] = _grid["Opened"].dt.strftime("%b %Y")
        _grid["Closed month"] = _grid["Closed"].dt.strftime("%b %Y")

        with st.expander(f"📋 Closed Trade History ({len(_grid)} trades, newest first)", expanded=False):
            _filter_cols = ["Stock", "Result", "Exit reason", "Opened month", "Closed month"]
            _fc = st.columns(len(_filter_cols))
            _shown = _grid
            for _col, _box in zip(_filter_cols, _fc):
                _opts = sorted(x for x in _grid[_col].dropna().unique() if x)
                _pick = _box.multiselect(_col, _opts, key=f"pt_hist_f_{_col}", placeholder="All")
                if _pick:
                    _shown = _shown[_shown[_col].isin(_pick)]
            _net_sum = float(_shown["Net ₹"].sum())
            st.caption(f"Showing {len(_shown)} of {len(_grid)} trades · net ₹{_net_sum:+,.0f}. "
                       "Click a column header to sort; pick values above to filter.")
            st.dataframe(
                _shown.drop(columns=["Opened month", "Closed month"]),
                hide_index=True, width="stretch",
                column_config={
                    **{c: st.column_config.NumberColumn(c, format="₹%.2f")
                       for c in ("Entry ₹", "SL ₹", "TP ₹", "Exit ₹")},
                    **{c: st.column_config.NumberColumn(c, format="₹%+.0f")
                       for c in ("P&L ₹ (gross)", "Net ₹")},
                    "Charges ₹ (est.)": st.column_config.NumberColumn(
                        "Charges ₹ (est.)", format="₹%.0f",
                        help="Estimated: STT, stamp duty, exchange/SEBI fees, GST, DP and brokerage"),
                    "Qty": st.column_config.NumberColumn("Qty", format="%d"),
                    "P&L %": st.column_config.NumberColumn("P&L %", format="%+.1f%%"),
                    "Opened": st.column_config.DatetimeColumn("Opened", format="DD MMM YYYY, HH:mm"),
                    "Closed": st.column_config.DatetimeColumn("Closed", format="DD MMM YYYY, HH:mm"),
                },
            )

        # Charts
        # Net of estimated charges (same as the header), in close order.
        _pnl_plot = all_closed.copy()
        _pnl_plot["pnl"] = _net_closed_pnl(_pnl_plot)
        _pnl_plot = _pnl_plot.dropna(subset=["pnl"])
        _pnl_plot["_closed_at"] = pd.to_datetime(
            _pnl_plot["exit_time"] if "exit_time" in _pnl_plot.columns else None,
            errors="coerce", format="ISO8601",
        ).fillna(pd.to_datetime(_pnl_plot.get("timestamp"), errors="coerce", format="ISO8601"))
        _pnl_plot = _pnl_plot.sort_values("_closed_at", na_position="first", kind="stable")
        if not _pnl_plot.empty:
            _chart_tab1, _chart_tab2 = st.tabs(["📊 P&L per Trade", "📈 Equity Curve"])

            with _chart_tab1:
                _fig_pnl = px.bar(
                    _pnl_plot, x="ticker", y="pnl",
                    color="pnl", color_continuous_scale="RdYlGn",
                    title="Realised P&L per Closed Trade, net of est. charges (₹)",
                    labels={"pnl": "P&L (₹)", "ticker": "Stock"},
                )
                _fig_pnl.update_layout(template="nse_pro", height=320,
                                       margin=dict(l=0, r=0, t=40, b=0))
                st.plotly_chart(_fig_pnl, width="stretch")

            with _chart_tab2:
                _eq_df = _pnl_plot.reset_index(drop=True)   # already in close order, net
                _eq_df["trade_no"]   = range(1, len(_eq_df) + 1)
                _eq_df["cumulative"] = _eq_df["pnl"].cumsum()
                # F1 audit exception: Plotly colour params don't parse CSS
                # custom properties, so read the token values directly.
                _eq_colors = [
                    _TK["bull"] if v >= 0 else _TK["bear"]
                    for v in _eq_df["cumulative"]
                ]
                _fig_eq = go.Figure()
                _fig_eq.add_trace(go.Scatter(
                    x=_eq_df["trade_no"], y=_eq_df["cumulative"],
                    mode="lines+markers",
                    line=dict(color=_TK["azure"], width=2.5),
                    marker=dict(color=_eq_colors, size=8, line=dict(width=1, color=_TK["ink"])),
                    fill="tozeroy",
                    fillcolor="rgba(33,150,243,0.08)",
                    name="Cumulative P&L",
                    customdata=_eq_df[["ticker", "pnl"]].values,
                    hovertemplate=(
                        "Trade #%{x} — %{customdata[0]}<br>"
                        "This trade: ₹%{customdata[1]:,.0f}<br>"
                        "Cumulative: ₹%{y:,.0f}<extra></extra>"
                    ),
                ))
                _fig_eq.add_hline(y=0, line_dash="dot", line_color="rgba(150,150,150,0.5)")
                _final_pnl = float(_eq_df["cumulative"].iloc[-1])
                _fig_eq.update_layout(
                    template="nse_pro", height=320,
                    title=f"Equity Curve — Total P&L ₹{_final_pnl:+,.0f} over {len(_eq_df)} trades",
                    xaxis_title="Trade Number",
                    yaxis_title="Cumulative P&L (₹)",
                    margin=dict(l=0, r=0, t=44, b=0),
                )
                st.plotly_chart(_fig_eq, width="stretch")

        # Trading Insights
        st.markdown("#### 📊 Trading Insights")
        # Net of estimated charges, like the header's "won" count (they disagreed when charges
        # ate a small gain).
        _pnl_ins = _net_closed_pnl(all_closed)
        _n_ins   = len(_pnl_ins)
        if _n_ins >= 2:
            _wins_ins = _pnl_ins[_pnl_ins > 0]
            _loss_ins = _pnl_ins[_pnl_ins < 0]
            _wr_ins   = len(_wins_ins) / _n_ins * 100
            _aw_ins   = float(_wins_ins.mean()) if not _wins_ins.empty else 0
            _al_ins   = float(_loss_ins.mean()) if not _loss_ins.empty else 0
            _pay_ins  = abs(_aw_ins / _al_ins)  if _al_ins != 0 else 0
            _exp_ins  = float(_pnl_ins.mean())   # average result per trade (break-evens count as 0)
            _wr_c     = "var(--bull)" if _wr_ins  >= 50 else "var(--bear)"
            _exp_c    = "var(--bull)" if _exp_ins >= 0  else "var(--bear)"
            _pay_c    = "var(--bull)" if _pay_ins >= 1.5 else "var(--amber)" if _pay_ins >= 1.0 else "var(--bear)"

            st.markdown(
                f'<div style="display:flex;gap:12px;margin-bottom:12px;flex-wrap:wrap">'
                f'<div style="flex:1;min-width:120px;background:var(--surface);border-radius:8px;padding:12px 14px;border-top:3px solid {_wr_c}">'
                f'<div class="t-label">Win Rate</div>'
                f'<div style="font-size:22px;font-weight:700;color:{_wr_c}">{_wr_ins:.0f}%</div>'
                f'<div style="font-size:11px;color:var(--dim)">{len(_wins_ins)}/{_n_ins} trades</div></div>'
                f'<div style="flex:1;min-width:120px;background:var(--surface);border-radius:8px;padding:12px 14px;border-top:3px solid {_pay_c}">'
                f'<div class="t-label">Payoff Ratio</div>'
                f'<div style="font-size:22px;font-weight:700;color:{_pay_c}">{_pay_ins:.2f}:1</div>'
                f'<div style="font-size:11px;color:var(--dim)">avg win / avg loss</div></div>'
                f'<div style="flex:1;min-width:140px;background:var(--surface);border-radius:8px;padding:12px 14px;border-top:3px solid {_exp_c}">'
                f'<div class="t-label">Expectancy</div>'
                f'<div style="font-size:22px;font-weight:700;color:{_exp_c}">₹{_exp_ins:,.0f}</div>'
                f'<div style="font-size:11px;color:var(--dim)">avg ₹ per trade</div></div>'
                f'<div style="flex:1;min-width:120px;background:var(--surface);border-radius:8px;padding:12px 14px;border-top:3px solid var(--azure)">'
                f'<div class="t-label">Avg Win</div>'
                f'<div style="font-size:22px;font-weight:700;color:var(--bull)">₹{_aw_ins:,.0f}</div>'
                f'<div style="font-size:11px;color:var(--dim)">avg loss ₹{abs(_al_ins):,.0f}</div></div>'
                f'</div>',
                unsafe_allow_html=True,
            )

            # FIX P9: normalise setup label before grouping
            if "reason" in all_closed.columns:
                _cl_copy = all_closed.copy()
                _cl_copy["pnl"] = _net_closed_pnl(_cl_copy)
                _cl_copy["win"] = _cl_copy["pnl"] > 0
                # Normalise: lowercase, strip leading emoji/whitespace, trim to 40 chars,
                # then strip trailing partial words so near-identical reasons group together
                def _normalise_reason(r):
                    import re
                    r = str(r or "Manual").lower().strip()
                    r = re.sub(r"^[\W_]+", "", r)    # strip leading non-word chars
                    r = r[:40].rsplit(" ", 1)[0]      # trim at last word boundary ≤40 chars
                    return r or "manual"
                _cl_copy["setup"] = _cl_copy["reason"].apply(_normalise_reason)
                _setup_g = (
                    _cl_copy.groupby("setup")
                    .agg(trades=("pnl", "count"), total_pnl=("pnl", "sum"), win_rate=("win", "mean"))
                    .sort_values("total_pnl", ascending=False)
                    .head(5)
                )
                if len(_setup_g) > 1:
                    st.caption("**Top setups by total P&L:**")
                    for _sn, _sr in _setup_g.iterrows():
                        _s_c = "var(--bull)" if _sr["total_pnl"] >= 0 else "var(--bear)"
                        st.markdown(
                            f'<div style="display:flex;justify-content:space-between;'
                            f'padding:4px 0;border-bottom:1px solid var(--sunken);font-size:12px">'
                            f'<span style="color:var(--ink-mid)">{_sn}</span>'
                            f'<span><span style="color:{_s_c};font-weight:700">₹{_sr["total_pnl"]:+,.0f}</span>'
                            f'&nbsp;<span style="color:var(--dim)">{int(_sr["trades"])} trades · '
                            f'{_sr["win_rate"]*100:.0f}% WR</span></span>'
                            f'</div>',
                            unsafe_allow_html=True,
                        )
        else:
            st.caption("Close at least 2 trades to see performance insights.")

        # Detailed statistics
        with st.expander("📈 Detailed Statistics", expanded=False):
            _pnl_s = _net_closed_pnl(all_closed)
            _n     = len(_pnl_s)
            _wins  = _pnl_s[_pnl_s > 0]
            _loss  = _pnl_s[_pnl_s < 0]
            _wr    = len(_wins) / _n * 100 if _n else 0
            _aw    = float(_wins.mean()) if not _wins.empty else 0.0
            _al    = float(_loss.mean()) if not _loss.empty else 0.0
            _pay   = abs(_aw / _al)      if _al != 0 else 0
            _exp   = float(_pnl_s.mean()) if _n else 0

            _st1, _st2, _st3, _st4, _st5 = st.columns(5)
            _st1.metric("Win Rate",     f"{_wr:.1f}%",
                        "Good (>50%)" if _wr > 50 else "Needs work")
            _st2.metric("Avg Win",      f"₹{_aw:,.0f}")
            _st3.metric("Avg Loss",     f"₹{_al:,.0f}")
            _st4.metric("Payoff Ratio", f"{_pay:.2f}:1",
                        "Good (>1.5)" if _pay > 1.5 else "Needs work")
            _st5.metric("Expectancy",   f"₹{_exp:,.0f}/trade",
                        "Positive edge ✓" if _exp > 0 else "Negative edge ✗",
                        delta_color="normal" if _exp >= 0 else "inverse")

            st.markdown("---")
            st.markdown(
                "**What these numbers mean:**  \n"
                "- **Win Rate**: % of trades that closed profitably. Aim for >45%.  \n"
                "- **Payoff Ratio**: Avg profit on winners ÷ avg loss on losers. Aim for >1.5  \n"
                "- **Expectancy**: Average ₹ earned per trade. Must be positive for a viable strategy."
            )

    # CSV export
    st.markdown("---")
    if not trades.empty:
        _export_bytes = trades.to_csv(index=False).encode()
        _safe_acc = st.session_state.get("pt_account", "MyAccount").replace(" ", "_")
        st.download_button(
            f"📥 Download Trade Journal — {st.session_state.get('pt_account','My Account')} (CSV)",
            data=_export_bytes,
            file_name=f"paper_trades_{_safe_acc}.csv",
            mime="text/csv",
        )


# ── Re-buy watch (owner, 21 Dec 2026): stopped-out paper BUYs watched for a recovery ──
def _render_rebuy_watch() -> None:
    import trade_store as _rw_ts
    from trading.rebuy_watch import WATCH_KEY
    _w = _rw_ts.kv_get(WATCH_KEY, {}) or {}
    if not _w:
        return
    st.markdown("#### 🔁 Re-buy watch")
    st.caption("Paper buys that closed at their stop, watched for 30 trading days. When one climbs "
               "8%+ off its low and is back in an uptrend, a BUY or WAIT signal appears here with "
               "why it fell and why it is rising. Updated once a day after 3 pm. No messages are sent.")
    st.dataframe(pd.DataFrame([{
        "Stock": t.replace(".NS", ""), "Stopped on": w.get("exit_date"),
        "Exit price": w.get("exit_price"), "Low since": w.get("low"), "Now": w.get("now"),
        "Score /90": w.get("score"), "Signal": w.get("signal", "—"), "Why": w.get("why", ""),
    } for t, w in sorted(_w.items(), key=lambda kv: kv[1].get("exit_date", ""), reverse=True)]),
        hide_index=True, use_container_width=True)


try:
    _render_rebuy_watch()
except Exception as _rw_e:
    import logging
    logging.getLogger("dashboard.paper_trades").warning("Re-buy watch failed: %s", _rw_e)


# ── Settings (moved to the bottom, 2026-11-25 UX review #20) ──────────────────
def _render_storage_test() -> None:
    import trade_store as _pers_ts
    with st.expander("🔌 Test storage connection", expanded=False):
        if st.button("Run connection test", key="pers_test_btn"):
            _secret_seen = False
            _masked = "—"
            _which = "—"
            try:
                _raw = _pers_ts._database_url()
                if _raw:
                    _secret_seen = True
                    import re as _re
                    _masked = _re.sub(r"://[^@]*@", "://***@", str(_raw))
                try:
                    import streamlit as _sst
                    if "database" in _sst.secrets and "url" in _sst.secrets["database"]:
                        _which = "[database].url"
                    elif "DATABASE_URL" in _sst.secrets:
                        _which = "DATABASE_URL (flat)"
                    else:
                        _which = "not found in st.secrets"
                except Exception as _we:
                    _which = f"secrets read error: {_we}"
            except Exception as _de:
                _which = f"diag error: {_de}"

            st.caption(f"🔎 Secret detected by app: **{'YES' if _secret_seen else 'NO'}**  ·  "
                       f"source: `{_which}`")
            if _secret_seen:
                st.caption(f"🔎 Using (password masked): `{_masked}`")

            _r = _pers_ts.validate_persistence()
            _c1, _c2, _c3 = st.columns(3)
            _c1.metric("Backend",    _r.get("backend", "—"))
            _c2.metric("Reachable",  "✅ Yes" if _r.get("reachable") else "❌ No")
            _c3.metric("Schema OK",  "✅ Yes" if _r.get("schema_ok") else "❌ No")
            if _r.get("error"):
                st.error(f"Error: {_r['error']}")
            elif _r.get("reachable") and _r.get("schema_ok") and not _r.get("ephemeral"):
                st.success("Connection good — persistence is working.")
            elif _r.get("ephemeral") and not _secret_seen:
                st.warning("The DATABASE_URL secret is **not being read** by the app.")
            elif _r.get("ephemeral") and _secret_seen:
                st.warning("Secret IS read but backend is still SQLite — likely old code is "
                           "running. Reboot the app from 'Manage app'.")
        else:
            st.caption("Click to verify the database is connected and the schema is valid.")


try:
    _render_storage_test()
except Exception as _st_e:
    import logging; logging.getLogger("dashboard.paper_trades").warning("Storage test panel failed: %s", _st_e)
