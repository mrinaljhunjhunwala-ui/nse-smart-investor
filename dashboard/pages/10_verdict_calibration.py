"""
📏 Verdict Calibration & Shadow Trades — page 18

The single most important page in the app for a long-term investor: it
answers "is the model actually right?" and "what would you have made if
you'd taken every BUY it emitted?"

Two views, one ledger:

  1. CALIBRATION — for every FinalVerdict the app has ever emitted (from
     the Analyze Stock page + every pick card on Command Centre and
     Watchlist), fetch the forward return at 1d / 5d / 20d / 60d / 250d
     and pair it with the same-day NIFTY return so we compute alpha (excess
     over the index). Then group by verdict / conviction bucket / subsystem
     labels to show a real hit-rate table with Wilson lower bounds — no
     credit for market moves, no fine-print-hiding of small samples.

  2. SHADOW TRADES — every STRONG BUY / BUY the model emitted appears here
     with the P&L you'd have realised holding to the horizon. This is the
     "winners you skipped" list. There's nothing to configure — a shadow
     trade is created automatically the moment a pick card renders or you
     open Analyze Stock. Failure modes are honest: shadow with return -8%
     is a bad call the model made; you don't get to unlog it.

Design notes
────────────
* Everything is FREE data. Forward prices come via data.fetcher.fetch_single
  (Stooq → Yahoo fallback). No new dependency, no API key.
* Backfill runs on page load, at most 200 log rows per call, so a cold
  page comes up in a second or two even after months of accumulation.
* Persistence follows the paper-trades pattern: SQLite by default (ephemeral
  on Streamlit Cloud), Postgres if DATABASE_URL is set (survives redeploys).
  The warning banner from paper trades applies here too — an ephemeral DB
  means every redeploy resets the calibration history. For this feature to
  be worth anything long-term, set DATABASE_URL. See dashboard/DB_SETUP.md.
"""
from __future__ import annotations

import os
import sys
import pathlib

import pandas as pd
import streamlit as st

# ── Path bootstrap (matches the rest of dashboard/pages/*.py) ────────────────
_ROOT = str(pathlib.Path(__file__).resolve().parents[2])
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from analysis import verdict_ledger as _vl        # noqa: E402
import trade_store as _store                       # noqa: E402
from dashboard.shared.design import apply_design   # noqa: E402
from dashboard.shared.nav import render_sidebar    # noqa: E402
from dashboard.shared.chart_helpers import render_top_bar  # noqa: E402
from dashboard.shared.tokens import COLORS as _TK  # noqa: E402
from dashboard.shared.ui_components import section_header  # noqa: E402
from analysis.action_labels import (                       # noqa: E402
    action_display_label as _act_label, verdict_display_label as _vd_label)


# FIX: this page previously called st.set_page_config, violating the
# "only dashboard/app.py may call set_page_config" rule. In practice this
# crashed the page whenever a user navigated to it after visiting any
# other page in the same session. Removed, and adding the shared
# apply_design / render_sidebar / render_top_bar so this internal-facing
# calibration page picks up the same chrome as every other page.
apply_design()
render_sidebar(current="Verdict Calibration")
render_top_bar()

st.markdown('<h1 class="page-title-serif">Verdict <em>Calibration &amp; Shadow Trades</em></h1>', unsafe_allow_html=True)

st.caption(
    "How accurate is the model, really? Every FinalVerdict this app has "
    "emitted is logged silently. This page fetches the forward return for "
    "every one that's had enough time to play out and shows the honest "
    "score — win rate, mean return, alpha vs NIFTY, Wilson lower bound."
)

_scoreboard_slot = st.container()   # the simple live scoreboard, filled once the ledger is read

# ── Stale-code guard ──────────────────────────────────────────────────────────
# Streamlit Cloud's in-place redeploy swaps page files but can keep an OLD
# analysis.verdict_ledger in memory; calling a function added by the deploy
# then crashed the page (AttributeError, 2026-09-30). Reload the module from
# disk once — what a manual reboot does — and only if that still fails, skip
# the newer sections with a notice instead of crashing.
_LEDGER_API = ("backfill_sector_returns", "evaluate_decision_rule",
               "regime_calibration", "REGIME_LOOKBACK_SESSIONS", "on_nifty", "benchmark_name")


def _missing_ledger_api() -> list:
    return [name for name in _LEDGER_API if not hasattr(_vl, name)]


if _missing_ledger_api():
    import importlib
    try:
        _vl = importlib.reload(_vl)
    except Exception as _reload_err:            # never let the guard itself crash
        st.caption(f"Ledger module reload failed: {type(_reload_err).__name__}")
    if _missing_ledger_api():
        st.warning(
            "🔄 **The app was updated but is still running older calibration code.** "
            "The sector baseline, regime split and evidence test are hidden until the "
            "app restarts (Manage app → ⋮ → Reboot app). Everything else below is current.",
            icon="⚠️",
        )
    else:
        st.caption("🔄 Calibration code was refreshed after an app update.")
_NEW_API = not _missing_ledger_api()

# ── What this page was meant to do, and what it does now ─────────────────────
# Dated record of how the measurement changed, so a reader can tell which
# numbers were produced under which rules. Append; never rewrite history.
_PAGE_CHANGES = [
    ("2026-09-24", "Forward horizons counted calendar days, so “20 days” was ~14 sessions.",
     "Horizons are trading sessions after the verdict date."),
    ("2026-09-24", "Missing NIFTY returns fell back to the raw return, crediting market moves as skill.",
     "α is blank (not guessed) when NIFTY's return is unavailable."),
    ("2026-09-27", "Verdicts were dated by the server's UTC clock; early-morning and pre-open scans "
                   "landed on the wrong day.",
     "Each verdict is dated to the NSE session its price came from (IST, weekends and holidays skipped)."),
    ("2026-09-28", "Backfill always took the 200 newest verdicts — too recent to score — so it updated "
                   "0 rows per visit; only 41 of 487 old verdicts ever got a 1-session return.",
     "Backfill picks verdicts whose horizon has actually arrived; the backlog cleared in three visits."),
    ("2026-09-28", "Verdicts whose price history never loads (delisted tickers) were re-fetched forever.",
     "They are retired after 5 confirmed misses; outages and late data never count as misses."),
    ("2026-09-29", "Picks from the same day were treated as independent trials, overstating certainty.",
     "Every table also counts days; the day-based Wilson bound is the honest number."),
    ("2026-09-29", "No view of market conditions — results from one falling month looked general.",
     "“By market regime” splits calls by NIFTY's trend before each call."),
    ("2026-09-29", "No agreed bar for “the model works”, so any number could be read as success.",
     "A pre-registered evidence test (fixed before the data matured; 30-day floor)."),
    ("2026-09-30", "Beating NIFTY couldn't be told apart from the pick's sector simply holding up.",
     "α vs own sector: each pick against a peer basket of its sector's stocks."),
    ("2026-10-02", "One evidence test pooled every market condition, though history shows the "
                   "score's edge only in rising markets.",
     "A second pre-registered test counts only verdicts logged while NIFTY was rising; the first is "
     "unchanged."),
    ("2026-10-05", "A failed ledger read (busy database right after a restart) looked like an empty "
                   "ledger: the evidence test showed “0 verdicts over 0 days”.",
     "A failed read is retried once, then shown as “couldn't read the ledger” — never as zero."),
    ("2026-11-09", "Every list's picks were pooled, so a weak list could hide behind a strong one and "
                   "down-setups were scored as if they were up-calls.",
     "“Results by list” grades each list on its own, after costs, with down-setups as down-calls, "
     "plus a separate pre-registered Tomorrow's Watchlist test."),
    ("2026-12-28", "The three pass/fail tests compared picks with the Nifty, which holds only the 50 "
                   "largest companies.",
     "They compare with the average stock of the scan list. Switched after results were visible; the "
     "Nifty reading stays in small print under each test."),
]

with st.expander("🛠 What this page was meant to do — and what it does now", expanded=False):
    st.markdown(
        "**Meant to do:** show, honestly, whether the model's past calls were right — "
        "without crediting market moves, hiding small samples or letting anyone pick the "
        "flattering number after the fact.\n\n"
        "**How it has changed:**"
    )
    st.dataframe(
        pd.DataFrame(_PAGE_CHANGES, columns=["Date", "Before", "Now"]),
        hide_index=True, width="stretch",
    )
    st.caption(
        "Still true today: samples are small and come mostly from one falling market; "
        "20-session windows from nearby days overlap; nothing here is investment advice."
    )

# ── Backend + freshness banner ────────────────────────────────────────────────
_backend = _store.backend_name()
if _backend == "sqlite":
    st.warning(
        "🗄 Storage is **SQLite** (ephemeral on Streamlit Cloud). Every redeploy "
        "resets the verdict ledger — a 20-day calibration needs 20 days of "
        "uninterrupted deploy. For durable calibration set **DATABASE_URL** "
        "(any hosted Postgres database). See `dashboard/DB_SETUP.md`.",
        icon="⚠️",
    )

# ── Backfill (throttled: at most once per 30 min per process, audit F4) ───────
# The nightly tools/backfill_ledger.py does the real work; this only tops up.
from dashboard.shared.cache import (                       # noqa: E402
    ledger_backfill_throttled as _backfill_throttled,
    load_full_ledger_cached as _load_full_ledger_cached,
)
_force_bf = st.session_state.pop("_cal_force_backfill", False)
with st.spinner("Fetching forward returns for eligible verdicts…"):
    _stats = _backfill_throttled(max_rows=200, force=_force_bf)

with st.expander("Diagnostics", expanded=False):
    _col1, _col2, _col3, _col4 = st.columns(4)
    _col1.metric("Backend", _backend.upper())
    _col2.metric("Rows scanned this load", _stats.get("scanned", 0))
    _col3.metric("Rows updated", _stats.get("updated", 0))
    _col4.metric("Tickers fetched", _stats.get("tickers_fetched", 0))
    if _stats.get("skipped"):
        st.caption("Forward-return top-up ran recently in this process; skipped this load.")
    if st.button("Fetch forward returns now", key="cal_backfill_btn"):
        st.session_state["_cal_force_backfill"] = True
        st.rerun()

def _ledger_read_error(df) -> "str | None":
    """Error type if `df` is empty because the ledger read failed. getattr: an
    in-memory module from before a redeploy has no ledger_error()."""
    fn = getattr(_vl, "ledger_error", None)
    return fn(df) if fn else None


def _ledger_unavailable(err: str, what: str) -> None:
    st.warning(
        f"**Couldn't read the verdict ledger right now** ({err}), so {what} is unknown — "
        "not zero. This usually means the database is busy, e.g. just after an app restart; "
        "reload in a minute.",
        icon="⏳",
    )


# One cached full read per ledger change / day (audit F4); every table below reuses it.
_ledger_all = _load_full_ledger_cached()   # FIX CAL-LIMIT (#26): full ledger, no 5000 cap
_ledger = _ledger_all


def _led_kw(fn) -> dict:
    """{'ledger': the cached full frame} when `fn` accepts it, so the calibration
    functions reuse this page's one read instead of each re-reading the table."""
    import inspect
    try:
        return {"ledger": _ledger_all} if "ledger" in inspect.signature(fn).parameters else {}
    except (TypeError, ValueError):
        return {}
if _ledger_read_error(_ledger):
    _ledger_unavailable(_ledger_read_error(_ledger), "every number on this page")
    st.stop()
if _ledger.empty:
    st.info(
        "No verdicts logged yet. Open the **🔍 Analyze Stock** page for any "
        "ticker, or visit **🎯 Command Centre** / **⭐ My Watchlist** — every "
        "verdict rendered there is captured here automatically. Come back in "
        "a few days once the first 5-day forward returns have played out."
    )
    st.stop()

# ── Simple live scoreboard (owner, 28 Dec 2026): each method against the average stock, by month ─
def _render_method_scoreboard() -> None:
    import html as _html

    from analysis import method_scoreboard as _ms
    from analysis.lab import book_stats as _bs
    from analysis.lab import ledger_read as _lr
    from analysis.lab.books import BOOKS as _books
    from dashboard.shared.cache import get_display_name as _disp
    from dashboard.shared.tokens import rgba as _rgba

    daily = _store.lab_kv_get(_bs.DAILY_KEY, None, user_id="_system") or {}
    calls = _ms.call_ledgers(_ledger_all, _lr.lab_ledger(_ledger_all))
    board = _ms.scoreboard(calls, daily)
    months = board["months"]
    if not months:
        return
    this_month = pd.Timestamp.now(tz="Asia/Kolkata").strftime("%Y-%m")
    tone = {"ahead": _rgba("bull", .38), "behind": _rgba("bear", .42), "level": _rgba("dim", .22),
            "none": "transparent"}

    def _mon(m):
        return pd.Timestamp(m + "-01").strftime("%b") + (" so far" if m == this_month else "")

    head = "".join('<th style="border:0;padding:2px;font-size:13px;font-weight:600;text-align:center">'
                   f'{_mon(m)}</th>' for m in months)
    body = ""
    for r in board["rows"]:
        if r["kind"] == _ms.ACCOUNT:
            body += (f'<tr><td colspan="{len(months)}" style="border:0;padding:20px 0 0;font-size:13px">'
                     '<b>Measured differently.</b> This row is a practice account\'s value over the whole month, '
                     'not single calls held 1 week. Don\'t compare it with the two rows above.</td></tr>')
        tds = ""
        for m in months:
            c = r["cells"].get(m)
            txt, t = _ms.cell_words(c)
            few = ('<div style="font-size:12px;font-weight:400">few days</div>'
                   if c and c["days"] < _ms.MIN_DAYS else "")
            size = "12px;color:var(--dim);font-weight:400" if t == "none" else "17px;font-weight:600"
            tds += (f'<td style="background:{tone[t]};border:0;border-radius:6px;padding:9px 2px;'
                    f'text-align:center;font-size:{size}">{txt}{few}</td>')
        # the name gets its own line, so all the months fit on a phone without sideways scrolling
        body += (f'<tr><td colspan="{len(months)}" style="border:0;padding:10px 0 2px"><b>{r["name"]}</b> '
                 f'<span style="font-size:13px;color:var(--dim)">{r["about"]}</span></td></tr><tr>{tds}</tr>')
    st.markdown(section_header("Did it beat the average stock?", "live results, not replays"),
                unsafe_allow_html=True)
    st.markdown("**+₹4** means ₹4 ahead of the average stock for every ₹100. **−₹4** means ₹4 behind. "
                "Green is ahead, red is behind.")
    st.markdown('<table style="border-collapse:separate;border-spacing:4px;table-layout:fixed;border:0;'
                f'width:100%"><tr>{head}</tr>{body}</table>', unsafe_allow_html=True)

    month = st.selectbox("Show the stocks behind", months[::-1], format_func=_mon, key="cal_board_month")
    scan = _store.lab_kv_get("lab_scan_latest", None, user_id="_system") or {}
    prices = {x["ticker"]: float(x["price"]) for x in scan.get("rows") or [] if x.get("price")}
    strategy = {b.key: b.strategy for b in _books}
    out = ""
    for key, name, _about, kind, book in _ms.METHODS:
        s = (_ms.call_stocks(calls[key], month) if kind == _ms.CALLS
             else _ms.book_stocks(_bs.results(_store.lab_trades(strategy[book]), prices), month))
        if not s["n"]:
            line = "no stocks with a result this month"
        else:
            w = _ms.stocks_line(s, lambda t: _html.escape(str(_disp(t) or t)))
            line = (f'{w["count"]}<br><span style="color:var(--bull)">Best:</span> {w["up"]}'
                    f'<br><span style="color:var(--bear)">Worst:</span> {w["down"]}')
        out += f'<div style="margin:0 0 12px"><b>{name}</b> · {line}</div>'
    st.markdown(out, unsafe_allow_html=True)
    since = calls["start"]
    both = (f" In {pd.Timestamp(since):%B} both count from {pd.Timestamp(since).day} {pd.Timestamp(since):%B}, "
            "Lab's first day with results." if since and since[:7] in months else "")
    st.caption("After about 0.3% charges, before tax. Main and Lab are measured the same way: how each stock moved "
               f"in the week after the BUY call.{both} Steady climbers: how each stock did from the day it was bought "
               "until it was sold, or until the last scan if still held. One month is mostly luck.")


try:
    with _scoreboard_slot:
        _render_method_scoreboard()
except Exception as _e:   # the scoreboard must never take the page down
    _scoreboard_slot.info(f"The scoreboard could not load right now ({type(_e).__name__}).")

# ── Filing and news marks (owner, 28 Dec 2026): graded like any other call ────
def _render_filing_marks() -> None:
    from analysis.news_rating import MIN_MARKS, mark_grades
    from data.news_log import load as load_marks

    table = mark_grades(load_marks())
    section_header("Do the filing marks mean anything?", "price move after each good / routine / bad mark")
    if table.empty:
        st.caption("No results or news have been marked yet.")
        return
    st.dataframe(table, hide_index=True, use_container_width=True)
    st.caption(f"A working filing reader would show good marks ahead of the average stock and bad marks behind. "
               f"Nothing is judged before {MIN_MARKS} marks have that result. Price change only.")


# ── App scorecard (owner review, 21 Dec 2026): one answer per part of the app ─
def _render_app_scorecard() -> None:
    import datetime as _dt

    from analysis import app_scorecard as _as
    from analysis.lab import book_stats as _bs
    from analysis.lab import ledger_read as _lr
    from analysis.lab.books import BOOKS as _books

    def _kv(key, user="default"):
        try:
            return _store.kv_get(key, None, user_id=user)
        except Exception:
            return None
    daily = _store.lab_kv_get(_bs.DAILY_KEY, None, user_id="_system") or _kv(_bs.DAILY_KEY, "_system") or {}
    levels = _as.ew_levels(_ledger_all, _as.avg_levels(daily))
    try:
        paper = _store.load_by_account("My Account")
    except Exception:
        paper = None
    rows = (_as.paper_rows(paper, levels, _dt.date.today())
            + _as.main_buy_rows(_ledger_all)
            + _as.watchlist_rows(_vl.with_list_buckets(_ledger_all))
            + _as.main_vs_lab_rows(_vl.with_list_buckets(_ledger_all), _lr.lab_ledger(_ledger_all))
            + _as.lab_rows(daily, {b.key: b.name.split(":")[0] for b in _books})
            + _as.kv_ledger_rows(_kv("rebuy_ledger"), "Re-buy watch signals", "r{h}", "avg{h}", (5, 10, 20))
            + _as.kv_ledger_rows(_kv("holding_guard_log", "_system"), "Holding-guard flags", "ret_{h}", "avg_{h}",
                                 (5, 10, 20), direction=-1,
                                 note="A flag 'made money' if the stock then fell; it beats when the "
                                      "stock did worse than the average stock (selling helped).")
            + _as.portfolio_rows(_kv(_as.PORTFOLIO_VALUE_KEY), levels)
            + _as.advice_rows(_kv("portfolio_advice_log", "_system")))
    section_header("Is each part of the app making money?",
                   "After ~0.3% charges, before tax, against the average NSE stock (equal weight), not the Nifty.")
    st.dataframe(_as.table(rows), hide_index=True, use_container_width=True,
                 column_config={"Note": st.column_config.TextColumn("Note", width="medium")})
    st.caption("Calls: 1 week = 5 trading days after the call, 1 month = 20, since start = the longest "
               "graded period of each call. Paper trades: closed in the last 7 / 30 days / ever. Lab books "
               "and portfolios: change over the last 5 / 20 recorded days / since tracking began. "
               "'About level' = within 0.5 points of the average stock. Real portfolios are tracked daily "
               "from 21 Dec 2026, so they read 'Too early' for a while.")
    with st.expander("Full numbers"):
        for _k, _lab in _as.WINDOWS:
            st.markdown(f"**{_lab}**")
            st.dataframe(_as.detail(rows, _k), hide_index=True, use_container_width=True)
    with st.expander("Two record fixes waiting for your OK: before and after"):
        for _r in _as.before_after(_ledger_all, paper, levels, _dt.date.today()):
            st.markdown(f"**{_r['Figure']}:** now {_r['Now']}, after {_r['After']}")
        st.caption("Rupees ahead (+) or behind (-) for every ₹100, after charges. Nothing is changed yet. First: Top "
                   "Picks marked 'watch' since 17 Dec would no longer count as BUY calls. Second: the average stock "
                   "would be counted from the evening before a trade was bought, as the Lab does.")


try:
    _render_app_scorecard()
except Exception as _e:   # the scorecard must never take the page down
    st.info(f"The app scorecard could not load right now ({type(_e).__name__}).")

try:
    _render_filing_marks()
except Exception as _e:
    st.info(f"The filing marks could not load right now ({type(_e).__name__}).")

# ── Freshness (audit 2026-12-06 #13) ─────────────────────────────────────────
_chk = pd.to_datetime(_ledger["checked_at"], errors="coerce").max() if "checked_at" in _ledger else pd.NaT
_fresh = (f"Outcomes last updated: **{_chk:%d %b %Y %H:%M}**" if pd.notna(_chk)
          else "Outcomes last updated: **not yet**")
if "ret_1d" in _ledger.columns and _ledger["ret_1d"].notna().any():
    _d1 = pd.to_datetime(_ledger.loc[_ledger["ret_1d"].notna(), "logged_date"], errors="coerce").max()
    if pd.notna(_d1):   # the session whose close settled the newest 1-session result
        _fresh += f"; latest settled session: **{_vl.horizon_target_date(_d1.date(), 1):%d %b %Y}**"
st.caption(_fresh)

# ── The answer, in plain words ────────────────────────────────────────────────
def _nifty_note(res: dict) -> None:
    """Small print under a test: the same test read against the Nifty."""
    low = res.get("wilson_lower_days_vs_nifty", res.get("hit_lower_pct"))
    word = {"met": "passing", "pass": "passing", "not_met": "not passing", "fail": "not passing",
            "unavailable": "not readable right now"}.get(res["status"], "too early to tell")
    st.caption(f"Against the Nifty (the 50 largest companies) instead: {word}"
               + (f", cautious estimate {low:.0f}% of days." if low is not None else "."))


# One card with the registered test's state, before any table: "is the model
# working?" Uses all sources, like the test itself. Descriptive only.
if _NEW_API and hasattr(_vl, "plain_summary"):
    _ps_res = _vl.evaluate_decision_rule(**_led_kw(_vl.evaluate_decision_rule))
    _ps_h = int(_ps_res["rule"]["horizon_days"])
    _ps_col = f"ret_{_ps_h}d"
    _ps_pending = 0
    if _ps_col in _ledger.columns:
        _ps_scope = _ledger[~_ledger["source"].isin(getattr(_vl, "PAUSED_SOURCES", {}))]
        if hasattr(_vl, "dedupe_picks"):
            _ps_scope = _vl.dedupe_picks(_ps_scope)
        _ps_wait = _ps_scope[_ps_scope["verdict"].isin(_vl.BULLISH_VERDICTS) & _ps_scope[_ps_col].isna()
                             & ~_vl.is_retired(_ps_scope)]
        _ps_pending = int(_ps_wait["logged_date"].nunique())
    _ps = _vl.plain_summary(_ps_res, pending_days=_ps_pending)
    _ps_tone = {"passing": "success", "failing": "warning", "unavailable": "warning"}.get(_ps["state"], "info")
    getattr(st, _ps_tone)(
        f"**Is the model working?** {_ps['headline']}\n\n{_ps['detail']}"
        + (f"\n\n{_ps['so_far']}" if _ps["so_far"] else ""),
        icon={"success": "✅", "warning": "⚠️", "info": "⏳"}[_ps_tone],
    )
    if _ps["state"] in ("too_early", "passing", "failing"):
        _pc1, _pc2 = st.columns(2)
        _pc1.progress(_ps["picks_progress"],
                      text=f"Scored picks: {_ps['picks']} / {_ps['picks_needed']}")
        _pc2.progress(_ps["days_progress"],
                      text=f"Separate days: {_ps['days']} / {_ps['days_needed']}")
        st.caption(
            f"The test: {_ps_h} sessions (~1 month) after each bullish read, did that day's picks "
            f"beat {_vl.benchmark_name(_ps_res['rule'])}? It answers only once both bars are full. "
            "Each stock counts once per day, "
            "and Momentum Leaders (paused since 2 Dec) is left out. The tables further down are "
            "the detail behind this card."
        )
        _nifty_note(_vl.evaluate_decision_rule(_vl.on_nifty(_ps_res["rule"]),
                                               **_led_kw(_vl.evaluate_decision_rule)))

# ── Last 5 trading days (owner, 2026-12-13) ──────────────────────────────────
# A quick read of the newest BUY / STRONG BUY calls, priced from the stored NSE
# closes (no network). WATCH and AVOID are left out: only buys are traded.
if hasattr(_vl, "last_days_buy_table"):
    st.markdown(section_header("Last 5 trading days: how did the BUY calls do?",
                               "since each call · after charges"), unsafe_allow_html=True)
    _l5_dates = sorted(_ledger.loc[_ledger["verdict"].isin(_vl.BULLISH_VERDICTS), "logged_date"]
                       .astype(str).str[:10].unique())[-5:]
    if not _l5_dates:
        st.info("No BUY or STRONG BUY calls logged yet.")
    else:
        _l5_since = pd.Timestamp(_l5_dates[0]).date() - pd.Timedelta(days=7)
        _l5 = _vl.last_days_buy_table(_ledger, _vl.recent_closes(_l5_since))
        st.dataframe(_l5, hide_index=True, use_container_width=True,
                     column_config={
                         "Avg % after charges": st.column_config.NumberColumn(format="%+.2f%%"),
                         "Average stock %": st.column_config.NumberColumn(format="%+.2f%%")})
        st.caption(
            f"Each stock counts once per day. “Since the call” runs from the price when the call was "
            f"logged to the latest stored NSE close; {_vl.ROUND_TRIP_COST_PCT:.2f}% round-trip "
            "charges (brokerage, taxes, slippage) are taken off, before tax. “Average stock” is the "
            "plain average of every stock the app scans over the same days, the fair yardstick. "
            "“None” means no closing price is stored after that day yet (for example the newest day)."
        )

# ── Results by list ───────────────────────────────────────────────────────────
# The card above pools every surface. Here each list is graded on its own —
# Top Picks, Momentum Leaders, each Tomorrow's Watchlist bucket — with
# down-setups judged as down-calls, a round-trip cost taken off, and a separate
# pre-registered Watchlist test. Uses every source, before the filter below.
if hasattr(_vl, "results_by_list"):
    st.markdown(section_header("Results by list", "each list on its own · after costs"),
                unsafe_allow_html=True)
    _rbl_rows = _vl.with_list_buckets(_ledger)
    _rbl_h = st.radio("Window", [5, 20], index=0, horizontal=True, key="_rbl_h",
                      format_func=lambda h: f"{h} sessions" + (" (~1 week)" if h == 5 else " (~1 month)"))
    _rbl = _vl.results_by_list(_rbl_rows, horizons=(_rbl_h,))
    _cost = _rbl.attrs.get("cost_pct", _vl.ROUND_TRIP_COST_PCT)
    if _rbl.empty:
        st.info("No list picks logged yet.")
    else:
        def _rate(r, col):
            if r[f"status_{_rbl_h}"] == "no data":
                return "waiting"
            if r[f"status_{_rbl_h}"] == "too early":
                return f"too early ({int(r[f'days_{_rbl_h}'])} of {_vl.LIST_MIN_DAYS} days)"
            return f"{r[col]:.0f}%"

        def _pts(v):
            return "—" if pd.isna(v) else f"{v:+.2f}%"

        _paused = getattr(_vl, "PAUSED_SOURCES", {})
        _rbl_show = pd.DataFrame({
            "List": [f"{lab} ({_paused[k.split(':')[0]]})" if k.split(":")[0] in _paused else lab
                     for lab, k in zip(_rbl["list"], _rbl["list_key"])],
            "What counts as a hit": _rbl["hit_means"],
            "Picks": _rbl[f"picks_{_rbl_h}"],
            "Days": _rbl[f"days_{_rbl_h}"],
            f"Hit vs Nifty ({_rbl_h} days)": [_rate(r, f"hit_pct_{_rbl_h}") for _, r in _rbl.iterrows()],
            "Cautious estimate": [_rate(r, f"hit_lower_pct_{_rbl_h}") for _, r in _rbl.iterrows()],
            "Avg vs Nifty after costs": _rbl[f"avg_vs_nifty_net_{_rbl_h}"].map(_pts),
            "Avg vs Nifty before costs": _rbl[f"avg_vs_nifty_{_rbl_h}"].map(_pts),
            "Avg vs all stocks (equal-weight)": (
                _rbl[f"avg_vs_all_{_rbl_h}"].map(_pts) if f"avg_vs_all_{_rbl_h}" in _rbl else "—"),
        })
        st.dataframe(_rbl_show, hide_index=True, width="stretch")
        _retired = _vl.is_retired(_rbl_rows)
        _rcol = f"ret_{_rbl_h}d"
        _r_unsettled = (_retired & _rbl_rows[_rcol].isna()) if _rcol in _rbl_rows else _retired
        _waiting = max(0, int((_rbl["picks_logged"] - _rbl[f"picks_{_rbl_h}"]).sum())
                       - int(_r_unsettled.sum()))
        _r_settled = int((_retired & _rbl_rows[_rcol].notna()).sum()) if _rcol in _rbl_rows else 0
        st.caption(
            f"**Hit** = on a given day, that list's picks went the flagged way against the Nifty over "
            f"the next {_rbl_h} sessions by more than a {_cost:.2f}% round-trip cost: up-lists (Top "
            "Picks, Momentum Leaders, breakouts, bullish reversals) by beating the Nifty, down-lists "
            "(breakdown risk, bearish reversals) by lagging it. Each **day** counts once, since "
            "same-day picks share one market move; a name repeated in a list on one day is one pick. "
            "**Cautious estimate** is the 95% lower bound of the hit rate given how few days there "
            f"are; below 50% means no better than a coin flip yet. Rates show once a list has "
            f"{_vl.LIST_MIN_DAYS} scored days. Returns run **close to close** from the close of the "
            "day each pick was logged (the ledger doesn't store next-day opens, so a Tomorrow's "
            f"Watchlist pick isn't priced at the next open). {_waiting:,} logged pick(s) are still "
            "inside their window. **Avg vs all stocks** compares with the plain average of every "
            "stock the app scans over the same days (each stock weighted equally), a fairer yardstick "
            "than the Nifty, which leans on a few giants. **Watch (not a buy)** rows are the list's "
            "WATCH reads, kept apart so they never count as buy calls. Averages stay blank (—) "
            "while a list is too early to score, and 'vs all stocks' stays blank when fewer than 80% "
            "of its picks have that benchmark. "
            "Past model output only, not investment advice."
            + (f" {_r_settled} pick(s) settled at their last price — the stock stopped trading."
               if _r_settled else "")
        )
        _rb_days = _rbl.attrs.get("rebuilt_days") or []
        if _rb_days:
            st.caption(
                f"Includes {len(_rb_days)} rebuilt day(s) ({', '.join(_rb_days)}): Tomorrow's "
                "Watchlist lists rebuilt after the fact from data up to that day's close, because "
                "the after-close scan did not run. They are left out of the test below."
            )
    if hasattr(_vl, "evaluate_watchlist_rule"):
        _wr = _vl.evaluate_watchlist_rule(_rbl_rows)
        _wrule = _wr["rule"]
        _wtone = {"pass": "success", "fail": "warning"}.get(_wr["status"], "info")
        getattr(st, _wtone)(
            f"**Tomorrow's Watchlist test** (registered {_wrule['registered_on']}): {_wr['summary']}",
            icon={"success": "✅", "warning": "⚠️", "info": "⏳"}[_wtone],
        )
        st.caption(
            f"Fixed in advance: every Watchlist bucket pooled, picks logged from "
            f"{_wrule['logged_from']}, {_wrule['horizon_days']} sessions, at least "
            f"{_wrule['min_verdicts']} scored picks over {_wrule['min_days']} separate days. "
            "Separate from the test in the card above, which it doesn't change."
            + (f" Counts live-logged picks only ({_wr['excluded_backfilled']} rebuilt pick(s) "
               "left out)." if _wr.get("excluded_backfilled") else "")
        )
        _nifty_note(_vl.evaluate_watchlist_rule(_rbl_rows, _vl.on_nifty(_wrule)))

# ── Source filter ─────────────────────────────────────────────────────────────
# Each surface logs its own verdicts. "All" keeps the pooled view; a single
# source shows how that surface's calls did on their own. The pre-registered
# evidence tests and Shadow trades keep their fixed scope regardless.
_SOURCE_LABELS = {
    "analyze_page": "Analyze Stock",
    "tomorrow_watchlist": "Tomorrow's Watchlist",
    "shadow_auto": "Shadow trades (auto)",
}
_by_source = _ledger.groupby("source").size().to_dict()
_src_choice = st.selectbox(
    "Source",
    options=[None, *sorted(_by_source, key=lambda s: -_by_source[s])],
    format_func=lambda s: (f"All sources ({len(_ledger):,})" if s is None else
                           f"{_SOURCE_LABELS.get(s, s.replace('_', ' ').title())} ({_by_source[s]:,})"
                           + (f" ({getattr(_vl, 'PAUSED_SOURCES', {})[s]})"
                              if s in getattr(_vl, "PAUSED_SOURCES", {}) else "")),
    key="_cal_source",
    help="Which surface's verdicts to score. Evidence tests and Shadow trades are unaffected.",
)
if _src_choice:
    _ledger = _ledger[_ledger["source"] == _src_choice]


def _src_kw(fn) -> dict:
    """{'source': choice} when `fn` takes it — an in-memory ledger module from
    before a redeploy may not (same failure as the stale-code guard above)."""
    import inspect
    try:
        kw = {"source": _src_choice} if "source" in inspect.signature(fn).parameters else {}
    except (TypeError, ValueError):
        kw = {}
    return {**kw, **_led_kw(fn)}

# ── Overview strip ────────────────────────────────────────────────────────────
_total = len(_ledger)
_by_verdict = _ledger.groupby("verdict").size().to_dict()
_played_20d = int(_ledger.get("ret_20d", pd.Series()).notna().sum())
_played_60d = int(_ledger.get("ret_60d", pd.Series()).notna().sum())

_o1, _o2, _o3, _o4 = st.columns(4)
_o1.metric("Verdicts logged", f"{_total:,}")
_o2.metric("Shadow trades", f"{int((_ledger['source'] == 'shadow_auto').sum()):,}")
_o3.metric("Played out ≥20d", f"{_played_20d:,}")
_o4.metric("Played out ≥60d", f"{_played_60d:,}")

# ── Live scorecard (out-of-sample record, audit #26) ──────────────────────────
# Each settled call's edge = direction × (return − Nifty return); AVOID calls
# count as ahead when the stock lagged. Stats run over non-overlapping periods
# of the horizon's length, so same-window picks aren't counted as independent.
if hasattr(_vl, "live_scorecard"):
    st.markdown(section_header("Live scorecard", "out-of-sample · since logging began"),
                unsafe_allow_html=True)
    _lc1, _lc2 = st.columns([1, 3])
    _lsc_h = _lc1.selectbox("Horizon", [1, 5, 20], index=1, key="_lsc_h",
                            format_func=lambda h: f"{h} session{'s' if h > 1 else ''}")
    _lsc = _vl.live_scorecard(horizon_days=_lsc_h, **_src_kw(_vl.live_scorecard))
    if _lsc.get("error"):
        st.caption(f"Live scorecard unavailable: {_lsc['error']}")
    elif _lsc["summary"].empty:
        _lc2.caption("No calls have settled at this horizon yet.")
    else:
        _lc2.caption(
            "Edge = return minus the Nifty's over the same window, sign-flipped for AVOID "
            "calls; 'vs all stocks' does the same against the equal-weight average of every "
            "stock the app scans. WATCH reads are not buys, so they sit in their own row and stay "
            "out of 'all' and 'bullish'. 'Independent periods' groups calls into non-overlapping "
            f"{_lsc_h}-session blocks — the honest sample size. "
            f"{_lsc['pending']:,} call(s) are still waiting for this horizon to pass "
            "(stocks that stopped trading are not counted as waiting). 'vs all stocks' is blank (—) "
            "when fewer than 80% of the calls have that benchmark; **N vs all stocks** says how many do."
        )
        _show = _lsc["summary"].rename(columns={
            "side": "Calls", "picks": "Settled", "sessions": "Sessions",
            "independent_periods": "Independent periods", "mean_edge_pct": "Mean edge vs Nifty %",
            "picks_ahead_pct": "Calls ahead %",
            "n_ew": "N vs all stocks",
            "mean_edge_ew_pct": "Mean edge vs all stocks (equal-weight) %",
            "picks_ahead_ew_pct": "Calls ahead of all stocks %",
            "periods_ahead_pct": "Periods ahead %",
            "periods_ahead_lower_pct": "Periods ahead, 95% lower %", "t_stat": "t (periods)",
            "evidence": "Read",
        })
        st.dataframe(_show, hide_index=True, width="stretch")
        if not _lsc["timeline"].empty:
            st.line_chart(_lsc["timeline"].set_index("logged_date")["mean_edge_pct"], height=160)
        st.caption("A record of past calls, not a forecast. Educational only — not investment advice.")

# ── Pre-registered evidence tests (fixed before each sample matured) ──────────
@st.cache_data(ttl=3600, show_spinner=False)
def _nifty_history():
    return _vl._fetch_history(_vl.NIFTY_BENCH)


if _NEW_API:
    _nifty_df = _nifty_history()
    if _nifty_df is None:
        _nifty_history.clear()          # don't pin a failed fetch for the cache TTL
    st.markdown(
        '<div class="t-h2" style="margin:14px 0 6px 0">🧾 Pre-registered evidence tests</div>',
        unsafe_allow_html=True,
    )
    _rules = [("All market conditions", None)]
    if hasattr(_vl, "DECISION_RULE_RISING"):
        _rules.append(("Rising NIFTY only", _vl.DECISION_RULE_RISING))
    for _rule_name, _rule_def in _rules:
        _rule_res = (_vl.evaluate_decision_rule(_rule_def, nifty_df=_nifty_df,
                                                **_led_kw(_vl.evaluate_decision_rule)) if _rule_def
                     else _vl.evaluate_decision_rule(**_led_kw(_vl.evaluate_decision_rule)))
        if _rule_res["status"] == "unavailable":
            st.caption(f"**{_rule_name}.**")
            _ledger_unavailable(_rule_res.get("error") or "unknown error",
                                "this test's progress")
            continue
        _rule = _rule_res["rule"]
        _scope = (f" logged on days when NIFTY was **{_rule['regime'].lower()}** over the prior "
                  f"{_vl.REGIME_LOOKBACK_SESSIONS} sessions" if _rule.get("regime") else "")
        _reads = " + ".join(_vd_label(v).rstrip(" ▲") for v in _rule["verdicts"])
        _rule_txt = (
            f"**{_rule_name}.** At **{_rule['horizon_days']} sessions**, pooling "
            f"**{_reads}** reads{_scope}, with at least **{_rule['min_verdicts']} "
            f"verdicts** across **{_rule['min_days']} separate days**: the day-clustered Wilson lower "
            f"bound on *the day's picks beat {_vl.benchmark_name(_rule)}* must be above "
            f"**{_rule['threshold_pct']:.0f}%**. "
            f"Registered {_rule['registered_on']}, when the yardstick moved from the Nifty to the "
            "average stock (after results were visible)."
        )
        if _rule.get("regime"):
            _rule_txt += (" Added because the 5-year replay found the score's edge only in rising "
                          "markets, while early live verdicts were logged in a falling one.")
        _wl = _rule_res["wilson_lower_days_vs_nifty"]
        _progress = (f"Now: **{_rule_res['n_alpha']}** verdicts over **{_rule_res['alpha_days']}** "
                     f"days compared with {_vl.benchmark_name(_rule)}"
                     + (f" · day-clustered Wilson lower **{_wl:.1f}%**" if _wl is not None
                        else ""))
        st.caption(_rule_txt + (" Scored on **all sources**: the registered rule is not "
                                "re-cut by the source filter." if _src_choice else ""))
        if _rule_res["status"] == "insufficient":
            st.info(f"**Not enough data yet.** {_progress}. Until both floors are reached, no "
                    "conclusion either way is supported.")
        elif _rule_res["status"] == "met":
            st.success(f"**Criterion met.** {_progress}. On its own past calls, the model's picks "
                       f"beat {_vl.benchmark_name(_rule)} on enough days to clear the bar. Caveat: forward windows of "
                       "nearby days overlap, so this is weaker evidence than the day count "
                       "suggests. Descriptive only — not advice.")
        else:
            st.warning(f"**Criterion not met.** {_progress}. On its own past calls, the model has "
                       f"not yet shown it beats {_vl.benchmark_name(_rule)} more reliably than chance. "
                       "Descriptive only.")
        _nifty_note(_vl.evaluate_decision_rule(_vl.on_nifty(_rule), nifty_df=_nifty_df,
                                               **_led_kw(_vl.evaluate_decision_rule)))

st.markdown("---")

# ── Section A — Calibration by verdict × horizon ─────────────────────────────
st.markdown(
    '<div class="t-h2" style="margin:14px 0 6px 0">'
    '📊 Hit rate by verdict</div>',
    unsafe_allow_html=True,
)
st.caption(
    "For each verdict, what percent of calls were right, and what did "
    "the average call earn vs NIFTY? A win follows the call's direction: "
    "BUY wins when the stock rose (beat NIFTY), AVOID wins when it fell (lagged NIFTY); "
    "HOLD has no win rate. **Watch (not a buy)** is a keep-an-eye-on read, not a buy call: its "
    "row is scored the up-way for reference only. **Win % (raw)** uses the forward return; "
    "**Win vs NIFTY %** uses α, counted only over rows "
    "where the NIFTY return is available (**N α**) — α is shown as blank, "
    "not the raw return, when NIFTY is missing. Wilson lower-bound is the "
    "floor on win rate given the sample size — a 100% win rate on 3 trades "
    "is a Wilson lower of ~44%, not 100%. Horizons are **trading sessions** "
    "after the verdict date."
)
st.caption(
    "⚠️ **Overlap caveat:** picks logged the same day share one market move, "
    "and a ticker viewed on consecutive days has overlapping windows, so rows "
    "are not independent — the row-level Wilson bounds are **optimistic**. "
    "**Days** counts distinct logging days; **Days beating NIFTY %** scores each "
    "day once (did that day's picks beat NIFTY on average?) and its Wilson "
    "lower bound is the more honest number."
)
st.caption(
    "🏭 **vs sector** compares each pick with its sector's peer basket (the daily "
    "median move of the sector's stocks, from stored NSE bhavcopy closes; the pick "
    "is one of them) over the same window. Beating NIFTY but not the sector means "
    "the sector did the work, not the stock selection. At 1–5 sessions it is "
    "noisier: a pick logged intraday was priced mid-session while the basket "
    "starts at that day's close. Blank until the stored closes cover the window."
)

# Shared column labels: raw win vs win-vs-NIFTY are labelled distinctly.
_WIN_COLS = {
    "mean_alpha": "α vs NIFTY %",
    "n_alpha": "N α",
    "win_rate": "Win % (raw)",
    "wilson_lower_win": "Wilson lower % (raw)",
    "win_vs_nifty": "Win vs NIFTY %",
    "wilson_lower_vs_nifty": "Wilson lower vs NIFTY %",
    "wins": "Wins (raw)",
    "n_days": "Days",
    "alpha_days": "Days with α",
    "day_win_vs_nifty": "Days beating NIFTY %",
    "wilson_lower_days_vs_nifty": "Wilson lower (days) vs NIFTY %",
    "mean_alpha_sector": "α vs sector %",
    "n_alpha_sector": "N α sector",
    "win_vs_sector": "Win vs sector %",
    "wilson_lower_vs_sector": "Wilson lower vs sector %",
    "sector_days": "Days with sector α",
    "day_win_vs_sector": "Days beating sector %",
    "wilson_lower_days_vs_sector": "Wilson lower (days) vs sector %",
}

_horizon_choice = st.radio(
    "Horizon",
    options=[1, 5, 20, 60, 250],
    format_func=lambda h: {1: "1 session", 5: "5 sessions", 20: "20 sessions (~1 mo)",
                            60: "60 sessions (~1 qtr)", 250: "250 sessions (~1 yr)"}[h],
    index=2,
    horizontal=True,
    key="_cal_horizon",
)

_cal = _vl.calibration_by(group_col="verdict", horizon_days=_horizon_choice,
                          **_src_kw(_vl.calibration_by))
if _ledger_read_error(_cal):
    _ledger_unavailable(_ledger_read_error(_cal), "the hit rate by verdict")
elif _cal.empty:
    st.info(
        f"No verdicts have played out for the **{_horizon_choice}-session** horizon "
        f"yet. Try a shorter horizon (1/5 sessions), or wait a few sessions."
    )
else:
    _cal = _cal.rename(columns={
        "n": "N",
        "mean_ret": f"Mean {_horizon_choice}-session %",
        "median_ret": f"Median {_horizon_choice}-session %",
        **_WIN_COLS,
    })
    # A brief interpretation line so the user doesn't have to squint.
    _buy_row = _cal[_cal["verdict"].isin(["BUY", "STRONG BUY"])]
    # Internal verdict keys stay as-is; the reader sees descriptive labels.
    st.dataframe(_cal.assign(verdict=_cal["verdict"].map(
        lambda v: "Watch (not a buy)" if v == "WATCH" else _vd_label(v))), hide_index=True, width="stretch")
    if not _buy_row.empty:
        # Audit 2026-12-06 #5: one pooled BUY + STRONG BUY row, not the best of the two.
        _pool = _vl.calibration_by(
            group_col="_pool", horizon_days=_horizon_choice, source=_src_choice,
            ledger=(_vl.dedupe_picks(_ledger_all[_ledger_all["source"] == _src_choice]
                                     if _src_choice else _ledger_all)
                    .pipe(lambda d: d[d["verdict"].isin(_vl.BULLISH_VERDICTS)])
                    .assign(_pool="bullish"))).rename(columns={"n": "N", **_WIN_COLS}).iloc[0]
        _bw = _pool["Wilson lower % (raw)"]
        _bwn = _pool["Wilson lower vs NIFTY %"]
        _ba = _pool["α vs NIFTY %"]
        _bd = _pool["Wilson lower (days) vs NIFTY %"]
        _bdays_raw = _pool["Days"]
        _bdays = 0 if pd.isna(_bdays_raw) else int(_bdays_raw)
        _ba_txt = "unavailable" if pd.isna(_ba) else f"{_ba:+.2f}%"
        _bwn_txt = "unavailable" if pd.isna(_bwn) else f"{_bwn:.1f}%"
        _bd_txt = "unavailable" if pd.isna(_bd) else f"{_bd:.1f}%"
        st.caption(
            f"👀 Uptrend / Strong Trend reads at {_horizon_choice} sessions: Wilson-lower raw win "
            f"rate **{_bw:.1f}%**, Wilson-lower win vs NIFTY **{_bwn_txt}** (rows), "
            f"**{_bd_txt}** counting each of the **{_bdays}** day(s) once; mean α "
            f"**{_ba_txt}** (both reads pooled, **{int(_pool['N'])}** picks). Below 50% means not yet "
            "reliably better than a coin flip."
        )

# ── Section A2 — Same calls, split by market regime ──────────────────────────
if _NEW_API:
    st.markdown(
        '<div class="t-h2" style="margin:18px 0 6px 0">🌗 By market regime</div>',
        unsafe_allow_html=True,
    )
    st.caption(
        f"Uptrend / Strong Trend reads split by whether NIFTY was rising or falling over the "
        f"{_vl.REGIME_LOOKBACK_SESSIONS} sessions **before** each call (no look-ahead). A model "
        "that only looks good in one regime has learned the market, not the stocks."
    )

    _reg = _vl.regime_calibration(horizon_days=_horizon_choice, nifty_df=_nifty_df,
                                  **_src_kw(_vl.regime_calibration))
    if _ledger_read_error(_reg):
        _ledger_unavailable(_ledger_read_error(_reg), "the regime split")
    elif _reg.empty:
        st.info(f"No Uptrend / Strong Trend reads have played out at {_horizon_choice} sessions yet.")
    else:
        _reg = _reg.rename(columns={
            "regime": "NIFTY regime",
            "n": "N",
            "mean_ret": f"Mean {_horizon_choice}-session %",
            "median_ret": f"Median {_horizon_choice}-session %",
            **_WIN_COLS,
        })
        st.dataframe(_reg, hide_index=True, width="stretch")
        if (_reg["NIFTY regime"] == "Unknown").all():
            st.caption("NIFTY history unavailable right now, so regimes can't be tagged.")

# ── Section B — Conviction calibration ────────────────────────────────────────
st.markdown("---")
st.markdown(
    '<div class="t-h2" style="margin:14px 0 6px 0">'
    '📈 Conviction calibration</div>',
    unsafe_allow_html=True,
)
st.caption(
    "Do higher-conviction Uptrend / Strong Trend reads beat the NIFTY by more? "
    "A well-calibrated model shows a clear upward slope. A flat line means "
    "conviction is noise. Bars are α vs NIFTY (return minus NIFTY's), each stock "
    "counted once per day; buckets with fewer than 5 picks are hidden."
)

_ret_col = f"ret_{_horizon_choice}d"
_nif_col = f"nifty_ret_{_horizon_choice}d"
if _ret_col not in _ledger.columns or _ledger[_ret_col].notna().sum() == 0:
    st.info(f"No {_horizon_choice}-day returns computed yet.")
else:
    _cal_df = _vl.dedupe_picks(_ledger)
    _cal_df = _cal_df[_cal_df["verdict"].isin(_vl.BULLISH_VERDICTS)].copy()
    _cal_df["alpha"] = (pd.to_numeric(_cal_df[_ret_col], errors="coerce")
                        - pd.to_numeric(_cal_df.get(_nif_col), errors="coerce"))
    _cal_df = _cal_df[_cal_df["alpha"].notna() & _cal_df["conviction"].notna()]
    if len(_cal_df) < 5:
        st.info(f"Only {len(_cal_df)} data points at {_horizon_choice}d — need at "
                f"least 5 for a meaningful chart.")
    else:
        # Bucket conviction 0-100 in 10-point bins; show mean return per bucket.
        _cal_df["bucket"] = (_cal_df["conviction"] // 10 * 10).astype(int)
        _agg = _cal_df.groupby("bucket").agg(
            mean_ret=("alpha", "mean"),
            n=("alpha", "count"),
        ).reset_index()
        _agg = _agg[_agg["n"] >= 5]
        _agg["mean_ret"] = _agg["mean_ret"].round(2)
        import plotly.graph_objects as go
        from dashboard.shared.chart_helpers import PLOT_COLORS as _PC
        # P2 · adopt the shared `nse_pro` template explicitly + token colours
        _fig = go.Figure()
        _fig.add_bar(x=_agg["bucket"], y=_agg["mean_ret"],
                     text=[f"n={n}" for n in _agg["n"]], textposition="outside",
                     marker_color=[_PC["bear"] if v < 0 else _PC["bull"]
                                   for v in _agg["mean_ret"]])
        _fig.add_hline(y=0, line_dash="dash", line_color=_PC["faint"])
        _fig.update_layout(
            template="nse_pro",
            xaxis_title="Conviction bucket (0-100)",
            yaxis_title=f"Mean {_horizon_choice}-session α vs NIFTY %",
            height=360, margin=dict(l=40, r=20, t=20, b=40),
        )
        st.plotly_chart(_fig, width="stretch")

# ── Section C — Per-subsystem hit rate ────────────────────────────────────────
st.markdown("---")
st.markdown(
    '<div class="t-h2" style="margin:14px 0 6px 0">'
    '🧪 Which subsystem is right most often?</div>',
    unsafe_allow_html=True,
)
st.caption(
    "The composite verdict is a decision tree over subsystems. If Technical "
    "Uptrend has a great hit rate but Thesis Positive has a poor one, that tells "
    "you where to lean — and where to improve."
)

_sub_choice = st.selectbox(
    "Subsystem",
    options=["composite_action", "valuation_posture", "thesis_verdict",
             "quality_flags"],
    format_func=lambda k: {
        "composite_action":  "Technical (composite_action)",
        "valuation_posture": "Valuation posture",
        "thesis_verdict":    "Thesis verdict",
        "quality_flags":     "Quality flag severity",
    }[k],
    key="_cal_subsystem",
)
_sub_tbl = _vl.calibration_by(group_col=_sub_choice, horizon_days=_horizon_choice,
                               **_src_kw(_vl.calibration_by))
if _ledger_read_error(_sub_tbl):
    _ledger_unavailable(_ledger_read_error(_sub_tbl), "the subsystem hit rate")
elif _sub_tbl.empty:
    st.info("Not enough data with this subsystem populated yet.")
else:
    _sub_tbl = _sub_tbl.rename(columns={
        "n": "N",
        "mean_ret":         f"Mean {_horizon_choice}-session %",
        "median_ret":       f"Median {_horizon_choice}-session %",
        **_WIN_COLS,
    })
    if _sub_choice == "composite_action":
        _sub_tbl[_sub_choice] = _sub_tbl[_sub_choice].map(_act_label)
    st.dataframe(_sub_tbl, hide_index=True, width="stretch")

# ── Section C-bis — Per-signal-tag hit rate (Tier 1 #3) ──────────────────────
st.markdown("---")
st.markdown(
    '<div class="t-h2" style="margin:14px 0 6px 0">'
    '🔬 Per-signal-tag calibration</div>',
    unsafe_allow_html=True,
)
st.caption(
    "Every verdict is a bundle of individual rules that fired — RSI oversold, "
    "volume surge, a BullEngulfing pattern, a valuation posture, etc. This "
    "table grades **each rule independently** by its own forward return. "
    "Tags with < 5 firings are hidden — they're statistical noise. Sort by "
    "Wilson lower to see which rules are the most reliable regardless of "
    "sample size."
)
_min_n = st.slider("Minimum firings per tag", 3, 30, 5, 1,
                    key="_cal_tag_minn")
from dashboard.shared.cache import tag_calibration_cached  # noqa: E402
_tag_tbl = tag_calibration_cached(_horizon_choice, _min_n, _src_choice or None)
if _ledger_read_error(_tag_tbl):
    _ledger_unavailable(_ledger_read_error(_tag_tbl), "the per-tag hit rate")
elif _tag_tbl.empty:
    st.info(
        "No signal tags with enough firings yet. Every time you open Analyze "
        "Stock, the sub-signals that contributed are recorded — after ~20-30 "
        "verdicts this table becomes meaningful."
    )
else:
    _tag_tbl = _tag_tbl.rename(columns={
        "n": "N", "tag": "Signal tag",
        "mean_ret":         f"Mean {_horizon_choice}-session %",
        "median_ret":       f"Median {_horizon_choice}-session %",
        **_WIN_COLS,
    })
    st.dataframe(_tag_tbl, hide_index=True, width="stretch")

# ── Section D — Shadow trades P&L ─────────────────────────────────────────────
st.markdown("---")
st.markdown(
    '<div class="t-h2" style="margin:14px 0 6px 0">'
    '👥 Shadow trades — the winners you skipped</div>',
    unsafe_allow_html=True,
)
st.caption(
    "Every Strong Trend / Uptrend read the model surfaced (whether or not you paper-"
    "traded it), with the actual return had you held to the horizon."
    + (" Always the auto-logged shadow source; the source filter above doesn't apply."
       if _src_choice else "")
)
_sh_horizon = st.select_slider(
    "Hold horizon",
    options=[1, 5, 20, 60, 250],
    value=20,
    format_func=lambda h: f"{h} sessions",
    key="_sh_horizon",
)
_sh = _vl.shadow_pnl(horizon_days=_sh_horizon, **_led_kw(_vl.shadow_pnl))
if _ledger_read_error(_sh):
    _ledger_unavailable(_ledger_read_error(_sh), "the shadow-trade record")
elif _sh.empty:
    st.info(
        "No shadow trades have played out for this horizon yet. Once you "
        "visit **🎯 Command Centre** or **⭐ My Watchlist** a few times, "
        "every Uptrend / Strong Trend card will start showing up here."
    )
else:
    _c1, _c2, _c3, _c4 = st.columns(4)
    _c1.metric("Shadow trades", f"{len(_sh):,}")
    _c2.metric(f"Mean {_sh_horizon}-session return",
               f"{_sh[f'return_{_sh_horizon}d_pct'].mean():+.2f}%")
    if "alpha" in _sh.columns:
        _alpha_ok = _sh["alpha"].dropna()
        _c3.metric("Mean α vs NIFTY",
                   f"{_alpha_ok.mean():+.2f}%" if len(_alpha_ok) else "unavailable",
                   f"n={len(_alpha_ok)}" if len(_alpha_ok) else None)
    _wins = int((_sh[f'return_{_sh_horizon}d_pct'] > 0).sum())
    _raw_txt = f"raw (return > 0): {_wins/len(_sh)*100:.1f}%"
    _a_ok = _sh["alpha"].dropna() if "alpha" in _sh.columns else pd.Series(dtype=float)
    if len(_a_ok):
        _c4.metric("Win vs NIFTY", f"{(_a_ok > 0).mean() * 100:.1f}%",
                   f"{int((_a_ok > 0).sum())}/{len(_a_ok)} · {_raw_txt}", delta_color="off")
    else:
        _c4.metric("Win vs NIFTY", "unavailable", _raw_txt, delta_color="off")

    # Colour-code the return column
    def _colour_ret(v):
        try:
            v = float(v)
        except (TypeError, ValueError):
            return ""
        if v > 0:
            return f"color: {_TK['bull']}; font-weight: 600;"
        if v < 0:
            return f"color: {_TK['bear']}; font-weight: 600;"
        return ""
    if "verdict" in _sh.columns:
        _sh = _sh.assign(verdict=_sh["verdict"].map(_vd_label))
    # Styler.map (pandas >= 2.1) replaced applymap, which pandas 3 removed.
    _style_map = getattr(_sh.style, "map", None) or _sh.style.applymap
    _sty = _style_map(
        _colour_ret,
        subset=[c for c in [f"return_{_sh_horizon}d_pct", "alpha"]
                if c in _sh.columns],
    ).format({
        "price_when_logged":        "{:,.2f}",
        f"exit_{_sh_horizon}d":     "{:,.2f}",
        f"return_{_sh_horizon}d_pct": "{:+.2f}%",
        f"nifty_{_sh_horizon}d_pct":  "{:+.2f}%",
        "alpha":                    "{:+.2f}%",
        "conviction":               "{:.0f}",
    }, na_rep="—")
    st.dataframe(_sty, hide_index=True, width="stretch")
    st.caption("Returns and α are close-to-close from the close of the session the "
               "call was logged in. *price_when_logged* is the price the page saw "
               "at logging time (often intraday) — shown for reference, not the "
               "base of the return.")

# ── Section E — Full ledger drilldown ─────────────────────────────────────────
st.markdown("---")
with st.expander("🗄 Full verdict ledger — last 200 entries", expanded=False):
    _keep = ["logged_date", "ticker", "verdict", "conviction", "confidence",
             "horizon", "composite_action", "tqs", "valuation_posture",
             "thesis_verdict", "quality_flags", "source",
             "ret_1d", "ret_5d", "ret_20d", "ret_60d", "ret_250d"]
    _keep = [c for c in _keep if c in _ledger.columns]
    _drill = _ledger[_keep].head(200).copy()
    for _c, _fn in (("verdict", _vd_label), ("composite_action", _act_label)):
        if _c in _drill.columns:
            _drill[_c] = _drill[_c].map(_fn)
    st.dataframe(_drill, hide_index=True, width="stretch")

st.caption(
    "**Sampling caveat:** this ledger reflects tickers you *actually looked at* "
    "or that surfaced in Top Picks / Watchlist — not a uniform sample of the "
    "NSE universe. Use it to judge whether the model was right on the calls "
    "it made to you, not as a market-wide backtest. Note the **🧪 Backtest** "
    "page is not a substitute either: it replays the separate rule-based "
    "RSI-MACD / Momentum strategies, not the composite score or these verdicts."
)
