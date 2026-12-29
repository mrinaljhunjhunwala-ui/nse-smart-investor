"""Command Centre - NSE Smart Investor (multipage page; body verbatim from app.py)."""
import os
import sys
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import threading
import streamlit as st

from dashboard.shared.design import apply_design
from dashboard.shared.nav import render_sidebar
from dashboard.shared.session_label import session_label, session_possessive  # noqa: E402
from dashboard.shared.picks_ui import render_pick_analysis
from dashboard.shared.chart_helpers import tick_pulse_tracker
from dashboard.shared.ui_components import ticker_hover_wrap
from dashboard.shared.cache import (
    get_top_picks,
    _persisted_top_picks_snapshot,   # FIX TP-FAST1 / FIX TP-NOOP1
    _sector_ranks_tuple,
    _sparkline_closes,
    _sparkline_svg,
    _trade_type,
    _picks_live_prices,     # FIX CC-LIVE1
    get_vix_info,
)
from dashboard.shared.trade_utils import (
    _display_label,            # Phase 2 UI honesty
    _paper_trade_popover,
)

apply_design()
# The sidebar is drawn at the END of this page: its live quotes used to hold the picks back.

# ───────────────────────── page body ─────────────────────────
# LAYOUT (mockup artboard 01, 2026-09-12 "proposed layout" artifact)
# Title → "What needs you" box → Main vs Lab → open paper trades → Top Picks →
# the market (five cells, posture, breadth line) → data-health strip.
#
# CC-COPY: the blocks this replaced (morning card, VIX/Nifty cards, "market
# mood" gauge, regime badge) carried instruction copy — "avoid new buys,
# protect capital", "trade your setups at plan size", "position sizing
# halved", "tighten stops". Everything here describes the market from data;
# nothing tells the user what to do (CLAUDE.md rule 1). The second, Top Picks
# ticker tape is dropped too: the top bar already runs a tape, and the audit
# (UI_AUDIT_2026-09 cluster A) flagged a marquee on a decision surface.
import datetime as _mb_dt
import html as _html

from analysis.score import (
    _regime_weights_enabled as _cc_rw_enabled, _BEAR_REGIMES as _cc_bear, grade_label as _grade_label,
)
from dashboard.shared.cache import (
    get_regime_snapshot, get_fii_dii_recent,
)
from dashboard.shared.chart_helpers import _index_strip_data
from dashboard.shared.ui_components import (
    gate_strip, chip_delta, fmt_inr,
)

_v2_flag = _cc_rw_enabled()   # default ON since 2026-09-24; NSE_USE_REGIME_WEIGHTS=0 disables

st.markdown('<h1 class="page-title-serif">Command <em>Centre</em></h1>', unsafe_allow_html=True)

_mb_now = _mb_dt.datetime.now(_mb_dt.timezone(_mb_dt.timedelta(hours=5, minutes=30)))
st.markdown(
    f'<p class="page-subtitle">{_mb_now.strftime("%a %d %b %Y · %H:%M IST")} · '
    'what needs you first. The market is further down.</p>',
    unsafe_allow_html=True,
)

try:
    _cc_vix_info = get_vix_info()
except Exception:
    _cc_vix_info = {}
_cc_vix_r = str(_cc_vix_info.get("regime", "unknown")).lower()
_cc_vix_v = _cc_vix_info.get("vix")


# ═══════════════════════════════════════════════════════════════════════════
# ── 2. TODAY'S TOP PICKS — full NSE-wide scan, stale-while-revalidate ──────
# ═══════════════════════════════════════════════════════════════════════════
# FIX (blanking on rescan): the old version called _home_top_picks() inside
# `with st.spinner(...)`, directly on the page's normal script run. On a
# cache-miss (cold start, or the 5-min TTL expiring), that call blocks for
# ~2 minutes — and because the Top Picks section literally hasn't executed
# yet on this run, there is nothing to show: the previous cards aren't "still
# there", they just haven't been re-drawn, so the whole section reads as
# blank/spinner until the scan finishes.
#
# Fix: the entire section is now an @st.fragment(run_every=...) — Streamlit
# reruns ONLY this fragment on its own timer, not the whole page. The last
# good scan result is kept in st.session_state and rendered immediately on
# every fragment run, BEFORE checking whether a refresh is needed. If the
# cached result is stale, a background thread kicks off _home_top_picks()
# without blocking the render — so the existing cards stay exactly as they
# are (with a small "refreshing…" note) until the new scan lands, at which
# point the next fragment tick swaps them in. Nothing ever goes blank.
#
# Universe: this scans get_universe("niftytotalmarket") inside
# _home_top_picks — the full ~745-ticker liquid NSE list (Nifty 500 +
# Microcap 250), not a Nifty-50-only set. FIX TP2: previously scanned only
# the narrower "nifty500" (~504 tickers) set, which under-used the wider
# universe already built in data/universe.py.

_PICKS_KEY = "_cc_top_picks"
_IST = _mb_dt.timezone(_mb_dt.timedelta(hours=5, minutes=30))  # chip shows IST even on a UTC host
_PICKS_TTL_SECONDS = 300  # matches _home_top_picks' own cache TTL


def _gen_at_local(gen_at: str) -> _mb_dt.datetime:
    """A snapshot's generated_at as naive local time, comparable with
    datetime.now(). The warmer stamps UTC (older stamps are naive UTC), so a
    bare fromisoformat() was 5.5 h off on an IST machine."""
    from utils.snapshot_time import parse_snapshot_timestamp  # not via trade_store — see cache.py
    _ts = parse_snapshot_timestamp(gen_at)
    return _ts.astimezone().replace(tzinfo=None) if _ts else _mb_dt.datetime.now()


def _picks_background_fetch(vix_regime: str, sector_ranks: tuple, force_live: bool = False) -> None:
    """Runs in a worker thread. Only touches st.session_state — never calls
    st.* UI functions, which are not safe off the main script thread.

    FIX (stuck-scanning bug): a bare threading.Thread has no Streamlit
    ScriptRunContext attached. Touching st.session_state with no context
    raises NoSessionContext on modern Streamlit — and since BOTH the
    try-block writes AND the except-block's own write below would raise,
    the exception from the except handler itself goes unhandled and the
    thread dies silently (it's a daemon thread) before the `finally` ever
    runs. That left `_fetching` stuck True forever, so the fragment kept
    showing "Running the first scan…" with no result ever landing. The
    caller now attaches the calling thread's ScriptRunContext to this
    thread via add_script_run_ctx() before starting it, so these
    session_state writes work normally.
    """
    try:
        # FIX SPEED1: get_top_picks() reads a scheduled scan snapshot from
        # trade_store first (written every 15 min by scripts/warm_top_picks.py
        # via GitHub Actions) and only falls back to a live ~2-min scan
        # (_home_top_picks, unchanged) if that snapshot is missing or stale.
        result = get_top_picks(vix_regime=vix_regime, sector_ranks=sector_ranks,
                               force_live=force_live)
        st.session_state[_PICKS_KEY] = result
        # FIX TP-NOOP1: record the snapshot's generated_at (when available)
        # so the next fragment tick can detect "snapshot unchanged" and skip
        # the whole refresh instead of spawning another bg thread every 5 min.
        # Live-scan results carry no generated_at — set to None so any future
        # persisted snapshot will look "different" and load in.
        _gen_at = result.get("generated_at") if isinstance(result, dict) else None
        st.session_state[f"{_PICKS_KEY}_gen_at"] = _gen_at
        # Anchor _ts to the snapshot's true generation time when available,
        # so the "Top Picks last updated" chip reflects when the scan
        # actually ran (not the round-trip time on this thread).
        if _gen_at:
            st.session_state[f"{_PICKS_KEY}_ts"] = _gen_at_local(_gen_at)
        else:
            st.session_state[f"{_PICKS_KEY}_ts"] = datetime.datetime.now()
        st.session_state[f"{_PICKS_KEY}_error"] = None
    except Exception as _e:
        st.session_state[f"{_PICKS_KEY}_error"] = str(_e)
    finally:
        st.session_state[f"{_PICKS_KEY}_fetching"] = False


import datetime


# FIX CC-FRESH → dashboard/shared/pick_freshness — pick-card freshness helper
# was extracted here so both Command Centre and My Watchlist use one impl.
# Local aliases kept so the test that scrapes _reanchor_levels + _COST_ROUNDTRIP_PCT
# out of this file still passes.
from dashboard.shared.pick_freshness import (
    COST_ROUNDTRIP_PCT as _COST_ROUNDTRIP_PCT,
    reanchor_levels as _reanchor_levels,
    compose_finalverdict_for_card as _compose_fv_for_card,
)
import importlib as _cc_il  # noqa: E402
import trading.watchlist_at_open as _cc_wao  # noqa: E402
if not hasattr(_cc_wao, "hold_stop"):   # Cloud's in-place redeploy can keep the old module
    _cc_wao = _cc_il.reload(_cc_wao)
_HOLD_PLAN = _cc_wao.NEW_RULE_PLAN


_CARD_GRADES = ("A+", "A", "B")  # pick cards badge only the top three grades


def _card_grade_tag(score: float) -> str:
    """Grade badge for a Top Picks card: analysis.score's grade, shown only
    for A+/A/B (lower grades get no badge)."""
    g = _grade_label(score)
    return g if g in _CARD_GRADES else ""


# FIX CC-FRAG — this decorator used to live above the old inline
# _reanchor_levels() helper (before it was extracted to pick_freshness).
# The extraction left the decorator dangling above the import block, which
# is a SyntaxError on real Python (streamlit-testing's AppTest was swallowing
# it as a startup error, so the local smoke test passed while the actual
# Streamlit Cloud runtime crashed with "invalid syntax" on ast.parse).
# The decorator belongs on _render_top_picks_section — that's what should
# rerun every 20s to keep the pick cards' live prices ticking.
@st.fragment(run_every=20)
def _render_top_picks_section(vix_regime: str, sector_tuple: tuple) -> None:
    _top_slot = st.container()   # "What needs you" sits above the picks, filled once they are known
    st.markdown("---")
    _tp_h1, _tp_h2 = st.columns([5, 2])
    with _tp_h1:
        # §9.4 typography scale · was st.markdown("### …"). Streamlit's own
        # h3 rendering doesn't match the scale (bolder, tighter, different
        # letter-spacing) so anchor headers stamp through the .t-h1 class
        # for consistency with other pages that will adopt this next.
        st.markdown(
            '<div class="t-h1" style="margin:6px 0 4px 0">'
            f'🔥 {session_possessive(title=True)} Top Picks — NSE Scan</div>',
            unsafe_allow_html=True,
        )
        st.caption(f"Strongest and weakest **trend-quality** setups from {session_possessive()} scan: "
                   "a rank of trend health, **not a forecast of returns**. Rescanned every ~15 min.")
    with _tp_h2:
        st.write("")
        _run_picks = st.button("🔎 Scan Now", key="cc_run_picks", width="stretch")

    from dashboard.shared.disclosures import (
        render_regime_reliability_note as _cc_regime_note,
        render_score_methodology as _cc_score_methodology,
    )
    _cc_score_methodology()

    # ── Decide whether a (re)scan is needed, then kick it off in the background ──
    _now = datetime.datetime.now()
    _last_ts = st.session_state.get(f"{_PICKS_KEY}_ts")
    _is_stale = (_last_ts is None) or ((_now - _last_ts).total_seconds() > _PICKS_TTL_SECONDS)
    _fetching = st.session_state.get(f"{_PICKS_KEY}_fetching", False)

    # FIX (stuck-scanning watchdog): if a scan has been "fetching" for longer
    # than any real scan should ever take, the background thread has died
    # (crashed, killed, or — before the ScriptRunContext fix above — a
    # NoSessionContext error) without ever resetting the flag. Self-heal
    # instead of showing "scanning…" forever.
    #
    # FIX TP-WATCHDOG1: raised 180 → 300 s. The user-facing copy in the
    # first-scan banner says the live scan "can take ~2 minutes", and the
    # underlying _home_top_picks worst case observed at 745 tickers × 16
    # workers on a bad Angel-throttle day is closer to 3 min, not 2. At the
    # old 180 s threshold a slow-but-healthy live scan could be falsely
    # marked "stalled and was reset automatically" while the bg thread was
    # still working — then it would land seconds later against session_state
    # already flipped to a fresh scan attempt, causing a needless second
    # 2-min scan on top of the one that would have succeeded. 300 s comfortably
    # brackets the real worst case while still self-healing a genuinely dead
    # thread within a fragment tick or two.
    # 300 → 480 s (2026-09-28): the full scan now takes ~215-225 s even on
    # GitHub's runners (warm_top_picks logs), and Streamlit Cloud is slower,
    # so a healthy live scan was being reset as "stalled" and restarted.
    _fetch_started = st.session_state.get(f"{_PICKS_KEY}_fetch_started")
    if _fetching and _fetch_started and (_now - _fetch_started).total_seconds() > 480:
        st.session_state[f"{_PICKS_KEY}_fetching"] = False
        st.session_state[f"{_PICKS_KEY}_error"] = (
            "Previous scan attempt stalled and was reset automatically."
        )
        _fetching = False
        _is_stale = True

    # ── FIX TP-FAST1 + FIX TP-NOOP1 — cheap snapshot peek before any bg work ──
    # Previously EVERY refresh (first render, and every 5 min thereafter) went
    # straight to the bg-thread path, which:
    #   (a) on first render, showed a scary "~2 minutes" banner even though the
    #       persisted snapshot returns in ~1 s from Postgres, and
    #   (b) on every 5-min tick, flashed the "🔄 Refreshing…" banner and paid
    #       a DB round-trip even though the warmer only advances the snapshot
    #       every 15 min — so 2 in 3 refreshes had nothing new to fetch.
    #
    # Fix: peek at the persisted snapshot's generated_at directly. If it hasn't
    # advanced since we last loaded it, no-op the whole refresh (no bg thread,
    # no banner). If it HAS advanced, load it synchronously — a Postgres KV
    # read is fast enough to do on the main thread. Only the true slow path
    # (Scan Now, or persisted snapshot genuinely missing / older than
    # _TOP_PICKS_MAX_AGE_SECONDS in trade_store) still spawns the bg thread
    # and shows the "~2 minutes" banner. This makes the common case both
    # faster (no bg thread ceremony) and quieter (no misleading banners).
    _prev_gen_at = st.session_state.get(f"{_PICKS_KEY}_gen_at")
    _needs_bg_scan = False
    if _run_picks:
        # User forced: skip the peek and go straight to the slow live-scan
        # path (Scan Now is the escape hatch for "the snapshot looks stale
        # even though the warmer says otherwise").
        _needs_bg_scan = True
    elif _is_stale:
        _snap_peek = _persisted_top_picks_snapshot()
        _snap_gen = _snap_peek.get("generated_at") if _snap_peek else None
        if _snap_peek is None:
            # No persisted snapshot at all (or it's older than the tolerance
            # window) — this is the real slow path. Bg thread + banner.
            _needs_bg_scan = True
        elif _snap_gen and _snap_gen == _prev_gen_at:
            # Snapshot unchanged since our last load — no work to do. Push our
            # local _ts forward so we don't re-peek every 20s fragment tick.
            st.session_state[f"{_PICKS_KEY}_ts"] = _now
            _last_ts = _now
            _is_stale = False
        else:
            # Snapshot advanced — swap it in synchronously. No bg thread, no
            # "refreshing…" banner flash, cards update in one clean render.
            st.session_state[_PICKS_KEY] = _snap_peek
            st.session_state[f"{_PICKS_KEY}_gen_at"] = _snap_gen
            # Anchor _ts to the snapshot's real generation time (not local
            # render time) so the "Top Picks last updated" chip below shows
            # when the scan actually ran, not when we happened to read it.
            st.session_state[f"{_PICKS_KEY}_ts"] = _gen_at_local(_snap_gen)
            st.session_state[f"{_PICKS_KEY}_error"] = None
            _last_ts = st.session_state[f"{_PICKS_KEY}_ts"]
            _is_stale = False

    if _needs_bg_scan and not _fetching:
        st.session_state[f"{_PICKS_KEY}_fetching"] = True
        st.session_state[f"{_PICKS_KEY}_fetch_started"] = _now
        _bg_thread = threading.Thread(
            target=_picks_background_fetch,
            args=(vix_regime, sector_tuple, bool(_run_picks)),
            daemon=True,
        )
        # FIX (stuck-scanning bug): without this, st.session_state writes
        # inside _picks_background_fetch raise NoSessionContext and the
        # thread dies before `_fetching` is ever reset to False — see the
        # docstring on _picks_background_fetch for the full failure chain.
        try:
            from streamlit.runtime.scriptrunner import add_script_run_ctx
            add_script_run_ctx(_bg_thread)
        except Exception as _ctx_e:
            import logging as _ctx_log
            _ctx_log.getLogger("dashboard.command_centre").warning(
                "Could not attach ScriptRunContext to Top Picks scan thread: %s", _ctx_e
            )
        _bg_thread.start()
        _fetching = True

    _picks = st.session_state.get(_PICKS_KEY)
    _err = st.session_state.get(f"{_PICKS_KEY}_error")

    # Status strip — always non-blocking; never replaces the cards below.
    if _picks is None and _fetching:
        st.info("⏳ Running the first scan of the full NSE universe — this can take ~2 minutes. "
                "This page will update on its own the moment it's ready; feel free to keep "
                "using the rest of Command Centre meanwhile.")
        _render_top(_top_slot, None, {})
        return
    if _picks is None and _err:
        st.error(f"⚠️ Last scan attempt failed: {_err}")
        _render_top(_top_slot, None, {})
        return
    if _picks is None:
        st.caption("Waiting for the first scan to start…")
        _render_top(_top_slot, None, {})
        return

    # Legacy persisted snapshots can be missing the "sells" list (see
    # cache._persisted_top_picks_snapshot — historically only required
    # "buys"). Normalize once so downstream accesses can't KeyError.
    _picks.setdefault("buys", [])
    _picks.setdefault("sells", [])

    if _fetching:
        st.markdown(
            '<div style="background:var(--sunken);border:1px solid var(--sunken);border-radius:8px;'
            'padding:6px 14px;margin-bottom:10px">'
            '<span style="font-size:12px;color:var(--bull)">🔄 Refreshing in the background — '
            'current picks below stay as-is until the new scan lands.</span></div>',
            unsafe_allow_html=True,
        )
    elif _last_ts:
        # FIX TP-NOOP1: the freshness chip now shows the snapshot's actual
        # generation time (from the warmer's generated_at, when the picks came
        # from the persisted snapshot) rather than the moment this session
        # happened to load them. Copy updated to match reality: the warmer
        # advances the snapshot every ~15 min in market hours, and the page
        # picks up the new one on its next 20s fragment tick — the old copy
        # ("auto-refreshes every 5 min") was true of the fragment cadence,
        # not of when the cards actually change.
        # FIX TP-VIX1: also surface the vix_regime the scan was scored under,
        # so it's obvious the picks reflect the market regime at scan time
        # (which may lag the live regime by up to ~15 min).
        _src = (_picks or {}).get("source") if isinstance(_picks, dict) else None
        _src_label = "live scan" if _src == "live_scan" else "scheduled scan"
        _snap_regime = ((_picks or {}).get("meta", {}) or {}).get("vix_regime")
        _regime_html = (
            f' <span style="color:var(--dim)">· regime <b style="color:var(--ink-mid)">{_snap_regime}</b></span>'
            if _snap_regime else ""
        )
        st.markdown(
            f'<div style="background:var(--sunken);border:1px solid var(--sunken);border-radius:8px;'
            f'padding:7px 14px;margin-bottom:10px;display:flex;justify-content:space-between;'
            f'align-items:center">'
            f'<span style="font-size:12px;color:var(--bull)">📊 Top Picks last scored: '
            f'<b>{_last_ts.astimezone(_IST).strftime("%H:%M:%S")} IST</b> '
            f'<span style="color:var(--dim)">({_src_label})</span>{_regime_html}</span>'
            f'<span style="font-size:11px;color:var(--faint)">Scan refreshes every ~15 min · '
            f'tap Scan Now to force a live rescan</span>'
            f'</div>',
            unsafe_allow_html=True,
        )

    # Universe staleness: one caption when the constituent CSV hasn't been
    # checked against NSE's lists in 45+ days (Sunday refresh job stopped).
    # No meta file / any error → nothing shown.
    try:
        from data.universe import stale_universe_warning
        _uni_warn = stale_universe_warning()
    except Exception:
        _uni_warn = None
    if _uni_warn:
        st.caption(f"⚠ {_uni_warn}")
    # The scan's price source (store / Yahoo) is listed under Data health details at the
    # bottom of the page (owner 2026-11-17: keep the picks area to picks).

    # ── FIX TP-VIX1: warn on regime mismatch ──
    # If VIX has flipped between when the snapshot was scored and now, the
    # picks (esp. their allow_buy gating and any regime-sensitive scoring)
    # may no longer be appropriate. This is deliberately a soft warning, not
    # an auto-rescan — the warmer will catch up within one 15-min tick, and
    # the escape hatch is "Scan Now" which is one click away below.
    _snap_meta_for_regime = (_picks or {}).get("meta", {}) or {}
    _snap_regime = _snap_meta_for_regime.get("vix_regime")
    _current_regime = vix_regime
    if (_snap_regime and _current_regime and _snap_regime != _current_regime):
        # Only actually flag it as a mismatch worth warning about if either
        # side is one of the risk-off regimes — a normal↔calm drift is not
        # meaningful for the scoring model (allow_buy is identical for both).
        _risk_off = {"fear", "panic"}
        _material = (_snap_regime in _risk_off) != (_current_regime in _risk_off)
        if _material:
            st.markdown(
                f'<div style="background:var(--sunken);border:1px solid var(--sunken);border-radius:8px;'
                f'padding:8px 14px;margin-bottom:10px">'
                f'<span style="font-size:12px;color:var(--amber)">⚠ VIX regime has shifted since '
                f'the last scan (was <b>{_snap_regime}</b>, now <b>{_current_regime}</b>). '
                f'The picks below were scored under the earlier regime. The scheduled scan '
                f'will catch up within ~15 min — or tap <b>Scan Now</b> above to force a '
                f'live rescan under the current regime.</span></div>',
                unsafe_allow_html=True,
            )

    # ── FIX TP1 (page side) — honest "no strong picks" banner + tier-aware cards ──
    _picks_meta = _picks.get("meta", {})

    # ── FIX TP-HEALTH1: scan-health chip when data-fetch degraded ──
    # _home_top_picks now records n_scanned / n_scored_ok / n_unavailable in
    # meta. When the unavailable fraction crosses UNAVAIL_WARN_FRACTION, show
    # a small chip so users understand a short Strongest-trends column reflects
    # a data-source problem (Stooq breaker open, Yahoo throttle, Angel token
    # expired), not a genuinely quiet market. Threshold is deliberate: below
    # ~10 % is normal noise (illiquid tail names, new listings without SMA200
    # history, etc.) and would just add banner fatigue.
    _UNAVAIL_WARN_FRACTION = 0.10
    _n_scanned    = int(_picks_meta.get("n_scanned", 0) or 0)
    _n_unavail    = int(_picks_meta.get("n_unavailable", 0) or 0)
    if _n_scanned > 0 and (_n_unavail / _n_scanned) >= _UNAVAIL_WARN_FRACTION:
        _pct = 100.0 * _n_unavail / _n_scanned
        # DT3 degraded-mode banner -- see dashboard/shared/ui_components.py.
        from dashboard.shared.ui_components import degraded_banner as _degraded
        st.markdown(
            _degraded(
                title="Data quality alert",
                detail=(f"<b>{_n_unavail}/{_n_scanned}</b> tickers ({_pct:.1f}%) "
                        f"were unavailable this scan — the pick list below is "
                        f"drawn from the remaining <b>{_n_scanned - _n_unavail}</b>. "
                        f"A source (Stooq / Yahoo / Angel) may be throttled "
                        f"or degraded."),
                fallback="Picks are still valid but the universe is narrower than usual.",
            ),
            unsafe_allow_html=True,
        )

    if _picks_meta.get("no_strong_picks"):
        st.markdown(
            '<div style="background:var(--sunken);border:1px solid var(--sunken);border-radius:8px;'
            'padding:10px 14px;margin-bottom:10px">'
            '<span style="font-size:13px;color:var(--amber)">⚠️ <b>No strong-trend setups '
            'in today\'s scan.</b> The names below are the closest watchlist-grade '
            'candidates — none currently clear the strong-trend score bar.</span></div>',
            unsafe_allow_html=True,
        )
    elif _picks_meta.get("n_strong_buys", 0) < len(_picks["buys"]):
        st.caption(
            f"📊 {_picks_meta.get('n_strong_buys', 0)} strong-trend setup(s) in today's scan — "
            "remaining cards below are watchlist-grade backfill, marked accordingly."
        )
    from dashboard.shared.edge_flags_ui import excluded_note as _cc_excluded_note
    # Shown under Data health details (bottom of page), not above the cards.
    st.session_state["_cc_excluded_note"] = _cc_excluded_note(_picks_meta.get("excluded"))

    # FIX CC-LOAD1 (original): this section used to batch-fetch live price,
    # re-anchor entry/SL/TP AND compute suggested qty for every buy+sell
    # ticker (up to ~40) on EVERY Command Centre rerun — real, unbounded
    # network cost paid whether or not anyone was about to act on any of it.
    # All three were removed; SL/TP re-anchoring + qty sizing still live only
    # in Deep Dive's on-demand Live Snapshot, for the one ticker actually
    # being looked at — sizing off a stale price is a worse failure mode
    # than a stale price label, so that boundary stays.
    #
    # FIX CC-LIVE1: price alone is reinstated, on the same bounded pattern
    # the old Top Picks ticker strip used (removed in #178) — one tiered
    # batch call (_picks_live_prices, cached 60s) for every ticker actually
    # on screen, not a fetch-per-card. This fragment reruns every 20s, but
    # the 60s cache means the live-price network cost only actually fires
    # once every 3rd rerun, same cost profile that strip had.
    _pk_tickers = tuple(sorted({b["ticker"] for b in _picks["buys"]} |
                               {s["ticker"] for s in _picks["sells"]}))
    _pk_first = not st.session_state.get("_cc_drawn")
    st.session_state["_cc_drawn"] = True
    _pk_live = {} if _pk_first else _picks_live_prices(_pk_tickers)
    _render_top(_top_slot, _picks, _pk_live)
    if _pk_first:
        st.caption("Showing the saved scan first. Live prices follow in about 20 seconds.")

    # Sparklines for the hover previews: prefetch ALL pick tickers once,
    # bounded pool + hard timeout, instead of one serial fetch per card
    # inside this 20 s fragment. Anything not back in time gets no sparkline.
    _pk_spark: dict = {}
    if _pk_tickers and not _pk_first:
        import concurrent.futures as _cc_fut
        _sp_pool = _cc_fut.ThreadPoolExecutor(max_workers=min(8, len(_pk_tickers)))
        try:
            _sp_futs = {_sp_pool.submit(_sparkline_closes, _t): _t for _t in _pk_tickers}
            _sp_done, _ = _cc_fut.wait(list(_sp_futs), timeout=6)
            for _f in _sp_done:
                try:
                    _pk_spark[_sp_futs[_f]] = _f.result(timeout=0)
                except Exception:
                    pass
        finally:
            _sp_pool.shutdown(wait=False, cancel_futures=True)

    # UX3 · live-tick pulse — one shared tracker for both Buy and Sell card
    # loops so a symbol that moves between the two lists compares against its
    # own last-seen price rather than starting over. commit() at the end of
    # the fragment tick prunes symbols no longer in the picks output.
    _pk_pulse, _pk_pulse_commit = tick_pulse_tracker("_cc_picks_prev")

    # Owner request 2026-11-17: 10 picks by default, all 20 on demand. The list still refreshes
    # with each scan; Today → Picks tracks all 20 with their move today.
    _pk_n = len(_picks["buys"])
    _pk_all = st.toggle(f"Show all {_pk_n}", key="cc_picks_show_all", value=False,
                        help="Command Centre shows the top 10; Today → Picks follows all of them.") \
        if _pk_n > 10 else True
    _pk_limit = None if _pk_all else 10

    if _picks["buys"] or _picks["sells"]:
        _cc_regime_note()   # nothing to caveat when the scan returned no names
    _pk_buy, _pk_sell = st.columns(2)
    with _pk_buy:
        st.markdown(
            '<div class="t-h2" style="margin:8px 0 6px 0">'
            '🟢 Strongest trends</div>',
            unsafe_allow_html=True,
        )
        if not _picks["buys"]:
            st.caption("No names in the strong-trend band in today's scan.")
        for _b in _picks["buys"][:_pk_limit]:
            _bl = _b["ticker"].replace(".NS", "")
            _tt_lbl, _tt_emo, _tt_col = _trade_type(_b.get("headline", ""))
            _grade_tag = _card_grade_tag(_b["score"])
            _is_watch_tier = _b.get("tier") == "watch"
            # Owner, 17 Dec 2026 (HIGH_BAR_2026-12): BUY only at score 75+ AND in an uptrend.
            _not_buy = _b.get("not_buy_reason")
            _wait = bool(_not_buy) or _is_watch_tier
            _action_lbl = "WATCH" if _wait else _display_label(_b["action"])
            _call_color = "var(--amber)" if _wait else "var(--bull)"
            _card_note = (
                f'Not a buy yet: {_html.escape(_not_buy)}. Buys need a score of 75+, an uptrend'
                f' and no one-day fall of 9.5% or more in the last 3 sessions.'
            ) if _not_buy else ""

            # The fuller check still runs for every card (it writes the track record); its own
            # label is not shown, only a warning when it disagrees with a BUY.
            try:
                _fv = _compose_fv_for_card(_b, tqs=None)
                if not _wait and _fv.verdict in ("WATCH", "HOLD", "AVOID"):
                    _card_note = f"Caution: a second check is less sure. {_html.escape(str(_fv.primary_reason))}"
            except Exception as _fv_e:
                import logging
                logging.getLogger("dashboard.command_centre").debug(
                    "FinalVerdict failed for %s: %s", _b.get("ticker"), _fv_e)

            # FIX CC-LIVE1: live price if the batch fetch resolved this
            # ticker, otherwise the same honest "(last close)" fallback as
            # before — never silently pretend a stale price is live.
            _b_lp = _pk_live.get(_b["ticker"])
            _b_live_price = float(_b_lp["price"]) if _b_lp else None

            # UX2 · hover preview on the ticker label — sparkline + live
            # price + score chip pre-baked into the anchor span. Cached
            # 5 min per ticker via _sparkline_closes, so the cost is one
            # 3-month fetch per pick per fragment refresh cycle at most.
            _b_hover_svg = _sparkline_svg(_pk_spark.get(_b["ticker"]) or [])
            _bl_hover = ticker_hover_wrap(
                _bl,
                sparkline_svg=_b_hover_svg,
                price=_b_live_price,
                chg_pct=(_b_lp.get("chg_pct") if _b_lp else None),
                score=_b.get("score"),
                sector=_b.get("sector", ""),
            )

            # FIX CC-FRESH — re-anchor entry/SL/TP to live price if it's
            # drifted > 0.5 % from the scored entry, and compute honest
            # cost-adjusted R:R. See _reanchor_levels() docstring above.
            _b_lvl = _reanchor_levels(
                float(_b.get("entry") or 0), float(_b.get("sl") or 0),
                float(_b.get("tp") or 0), _b_live_price,
            )
            if _b_lp:
                _b_up = (_b_lp.get("chg_pct") or 0) >= 0
                _b_chg = (f'{"▲" if _b_up else "▼"}{abs(_b_lp["chg_pct"]):.2f}%'
                          if _b_lp.get("chg_pct") is not None else "–")
                _b_pc = "var(--bull)" if _b_up else "var(--bear)"
                _b_live_span = (
                    f'now <b style="color:var(--ink)">₹{_b_lp["price"]:,.2f}</b> '
                    f'<span style="color:{_b_pc};font-weight:700">{_b_chg}</span> today'
                )
            else:
                _b_live_span = 'price from the last scan'

            # Owner, 17 Dec 2026: the hold-till-fade rule that won the Dec 2026 face-off replaces
            # the ATR stop / target / R:R / countdown plan on this card (the score is unchanged).
            _b_hold_sl = _cc_wao.hold_stop(_b_lvl["entry"])

            # UX3 · pulse the card when the live price ticks.
            _b_tick_cls = _pk_pulse(_b["ticker"], _b_live_price) if _b_live_price else ""
            st.markdown(
                f'<div class="pick-card{_b_tick_cls}" style="background:var(--sunken);'
                f'border-left:4px solid {_call_color};border-radius:10px;padding:11px 14px;margin-bottom:6px">'
                f'<div style="display:flex;justify-content:space-between;align-items:center;gap:8px">'
                f'<span style="font-size:17px;font-weight:700;color:var(--ink)">{_bl_hover}</span>'
                f'<span style="font-size:16px;font-weight:800;color:{_call_color}">{_action_lbl}</span></div>'
                f'<div style="font-size:12px;color:var(--ink-mid);margin-top:2px">'
                f'Score {_b["score"]:.0f} out of 90 · {_b_live_span}</div>'
                + (f'<div style="font-size:15px;color:var(--ink);margin-top:6px">'
                   f'Buy near <b>₹{_b_lvl["entry"]:,.2f}</b> · Sell if it falls to '
                   f'<b style="color:var(--bear)">₹{_b_hold_sl:,.2f}</b></div>'
                   if _b_lvl["entry"] else "")
                + (f'<div style="font-size:12px;color:var(--amber);margin-top:4px">{_card_note}</div>'
                   if _card_note else "")
                + '</div>',
                unsafe_allow_html=True,
            )
            if _b_lvl["entry"]:
                # Paper trade uses the RE-ANCHORED levels — a live-price
                # entry with SL/TP at the stale-scored values would set stops
                # in the wrong place from the moment the trade opens.
                # tp stays the internal ATR level: an order for the open still needs one, and
                # fills from 18 Dec drop it (trading/watchlist_at_open.NEW_RULE_FROM).
                _paper_trade_popover(
                    _b["ticker"], _b_lvl["entry"], _b_hold_sl, _b_lvl["tp"],
                    reason=f"Top Pick: {_b['headline'][:55]}",
                    key=f"cc_pick_{_b['ticker']}",
                    label=f"📌 Paper Trade {_bl}",
                )
            _b_why = [f"{_html.escape(str(_b['headline']))}", f"{_tt_lbl} setup"
                      + (f", grade {_grade_tag}" if _grade_tag else ""), _HOLD_PLAN]
            render_pick_analysis(_b, key_prefix=f"cc_buy_{_b['ticker']}", hold=True, compact=_b_why)
    with _pk_sell:
        st.markdown(
            '<div class="t-h2" style="margin:8px 0 6px 0">'
            '🔴 Weakest trends</div>',
            unsafe_allow_html=True,
        )
        if not _picks["sells"]:
            st.caption("No names in the weak/broken-trend band in today's scan.")
        for _sv in _picks["sells"][:_pk_limit]:
            _svl = _sv["ticker"].replace(".NS", "")
            # FIX CC-LIVE1: same bounded pattern as the Buy loop above —
            # price only, from the one shared _pk_live batch fetch already
            # done for every ticker on screen this rerun.
            _sv_lp = _pk_live.get(_sv["ticker"])
            if _sv_lp:
                _sv_up = (_sv_lp.get("chg_pct") or 0) >= 0
                _sv_chg = (f'{"▲" if _sv_up else "▼"}{abs(_sv_lp["chg_pct"]):.2f}%'
                           if _sv_lp.get("chg_pct") is not None else "–")
                _sv_pc = "var(--bull)" if _sv_up else "var(--bear)"
                _sv_live_html = (
                    f' · now <b style="color:var(--ink)">₹{_sv_lp["price"]:,.2f}</b> '
                    f'<span style="color:{_sv_pc};font-weight:700">{_sv_chg}</span> today'
                )
            else:
                _sv_live_html = ""
            _sv_live_price = float(_sv_lp["price"]) if _sv_lp else None
            _sv_tick_cls = _pk_pulse(_sv["ticker"], _sv_live_price) if _sv_live_price else ""
            # UX2 · hover preview — same pattern as the Buy loop above.
            _sv_hover_svg = _sparkline_svg(_pk_spark.get(_sv["ticker"]) or [])
            _svl_hover = ticker_hover_wrap(
                _svl,
                sparkline_svg=_sv_hover_svg,
                price=_sv_live_price,
                chg_pct=(_sv_lp.get("chg_pct") if _sv_lp else None),
                score=_sv.get("score"),
                sector=_sv.get("sector", ""),
            )
            st.markdown(
                f'<div class="pick-card{_sv_tick_cls}" style="background:var(--sunken);'
                f'border-left:4px solid var(--bear);border-radius:10px;padding:11px 14px;margin-bottom:6px">'
                f'<div style="display:flex;justify-content:space-between;align-items:center;gap:8px">'
                f'<span style="font-size:17px;font-weight:700;color:var(--ink)">{_svl_hover}</span>'
                f'<span style="font-size:16px;font-weight:800;color:var(--bear)">'
                f'{_display_label(_sv["action"])}</span></div>'
                f'<div style="font-size:12px;color:var(--ink-mid);margin-top:2px">'
                f'Score {_sv["score"]:.0f} out of 90{_sv_live_html}</div>'
                + '</div>',
                unsafe_allow_html=True,
            )
            render_pick_analysis(_sv, key_prefix=f"cc_sell_{_sv['ticker']}",
                                 compact=[_html.escape(str(_sv["headline"]))])

    # UX3 · freeze this pass' seen set. Symbols that dropped out of _picks
    # (e.g. a scan reshuffled the buy list) don't survive to next tick.
    _pk_pulse_commit()


# ── Open paper trades: a small box with names, overall P&L and today's move ──
# Owner 2026-11-17: the one-line entry-price strip went unused; they want a small
# box with the stock names, overall P&L, today's gain where a quote allows, and a
# button straight to Paper Trades.
@st.cache_data(ttl=60, show_spinner=False)
def _cc_paper_quotes(symbols: tuple) -> dict:
    if not symbols:
        return {}
    try:
        from utils.live_price import get_live_prices_batch
        return get_live_prices_batch([f"{s}.NS" for s in symbols], max_workers=8) or {}
    except Exception:
        return {}


def _signed_inr(v) -> str:
    if v is None:
        return "–"
    return f"{'+' if v >= 0 else '−'}₹{abs(v):,.0f}"


def _tone(v) -> str:
    return "dim" if v is None or abs(v) < 0.005 else ("bull" if v > 0 else "bear")


def _render_open_trades_line() -> None:
    try:
        import trade_store as _ts
        from dashboard.shared.trade_utils import open_trades_summary
        rows = _ts.fetch_open()
        syms = tuple(sorted({str(t).upper().replace(".NS", "") for t in
                             (rows["ticker"] if rows is not None and len(rows) else [])}))
        sm = open_trades_summary(rows, _cc_paper_quotes(syms))
    except Exception as _ot_e:
        import logging
        logging.getLogger("dashboard.command_centre").debug("open trades box failed: %s", _ot_e)
        return
    with st.container(border=True):
        _ot1, _ot2 = st.columns([5, 1], vertical_alignment="center")
        if sm["n"]:
            tot = (f'Overall P&L <b style="color:var(--{_tone(sm["pnl"])})">{_signed_inr(sm["pnl"])}'
                   + (f' ({sm["pnl_pct"]:+.2f}%)' if sm["pnl_pct"] is not None else "") + "</b>"
                   + f' · Today <b style="color:var(--{_tone(sm["day"])})">{_signed_inr(sm["day"])}</b>')
            if sm["n_unpriced"]:
                tot += f' <span style="color:var(--dim)">· {sm["n_unpriced"]} without a live price</span>'
        else:
            tot = '<span style="color:var(--dim)">No open paper trades.</span>'
        _ot1.markdown(
            f'<div style="font-size:16px;color:var(--ink)"><b>📂 Open paper trades · {sm["n"]}</b>'
            f'<span style="font-size:15px"> &nbsp;{tot}</span></div>', unsafe_allow_html=True)
        if _ot2.button("📂 Paper trades", key="cc_open_paper", width="stretch"):
            from dashboard.shared.nav import nav_to
            nav_to("Paper Trades")
        if sm["rows"]:
            chips = []
            for r in sm["rows"]:
                pct = f'{r["pnl_pct"]:+.1f}%' if r["pnl_pct"] is not None else "n/a"
                tip = _html.escape(f'{r["side"].lower()} {r["qty"]:.0f} @ ₹{r["entry"]:,.2f}'
                                   + (f' → ₹{float(r["price"]):,.2f}' if r["price"] else "")
                                   + (f' · today {_signed_inr(r["day"])}' if r["day"] is not None else ""))
                chips.append(
                    f'<span title="{tip}" style="display:inline-block;margin:2px 10px 2px 0;font-size:15px">'
                    f'<b>{_html.escape(r["symbol"])}</b> '
                    f'<span style="color:var(--{_tone(r["pnl_pct"])})">{pct}</span></span>')
            st.markdown(f'<div style="line-height:1.7">{"".join(chips)}</div>', unsafe_allow_html=True)


# ── "What needs you", then Main vs Lab, then open paper trades ──────────────
def _render_action_box(picks, live: dict) -> None:
    from utils import cc_actions
    try:
        import trade_store as _ts
        rows = _ts.fetch_open()
        rows = [] if rows is None or not len(rows) else rows.to_dict("records")
    except Exception as _e:
        import logging
        logging.getLogger("dashboard.command_centre").debug("action box trades failed: %s", _e)
        rows = None
    syms = tuple(sorted({str(r.get("ticker")).upper().replace(".NS", "") for r in (rows or [])}))
    sell, check = cc_actions.holdings_actions(picks, rows or [], _cc_paper_quotes(syms))

    buy_bits = []
    all_buys = cc_actions.buys(picks)
    for b in all_buys[:5]:
        pk = b["pick"]
        lp = (live.get(pk["ticker"]) or {}).get("price")
        lvl = _reanchor_levels(float(pk.get("entry") or 0), float(pk.get("sl") or 0),
                               float(pk.get("tp") or 0), float(lp) if lp else None)
        buy_bits.append(f'<b>{_html.escape(b["symbol"])}</b> near ₹{lvl["entry"]:,.2f}, '
                        f'sell if it falls to ₹{_cc_wao.hold_stop(lvl["entry"]):,.2f}')
    if picks is None:
        buy_html = "Still scanning."
    elif not buy_bits:
        buy_html = "Nothing new to buy today."
    else:
        buy_html = "<br>".join(buy_bits)
        if len(all_buys) > 5:
            buy_html += f'<br><span style="color:var(--dim)">and {len(all_buys) - 5} more below</span>'

    def _lines(items, none_text):
        return "<br>".join(f"<b>{_html.escape(s_)}</b> {_html.escape(why)}" for s_, why in items) or none_text

    if rows is None:
        sell_html, check_html = "Your practice trades could not be read just now.", ""
    else:
        sell_html = _lines(sell, "No practice trade needs selling.")
        check_html = _lines(check, "Nothing else in your practice trades.")

    def _row(word, color, body):
        return (f'<div style="display:flex;gap:14px;padding:8px 0;border-top:1px solid var(--hairline)">'
                f'<div style="min-width:64px;font-weight:800;color:var(--{color})">{word}</div>'
                f'<div style="font-size:14px;line-height:1.7;color:var(--ink)">{body}</div></div>')

    with st.container(border=True):
        st.markdown(
            '<div style="font-size:18px;font-weight:800;color:var(--ink);margin-bottom:6px">What needs you</div>'
            + _row("BUY", "bull", buy_html) + _row("SELL", "bear", sell_html)
            + (_row("CHECK", "amber", check_html) if check_html else "")
            + '<div style="font-size:12px;color:var(--dim);margin-top:4px">SELL and CHECK cover practice '
              'trades only. Your own shares are on My Portfolio, behind your PIN.</div>',
            unsafe_allow_html=True)


def _render_main_vs_lab() -> None:
    """The figures the server's 7 pm report saves (tools/main_vs_lab.py --json)."""
    import json
    from utils import cc_actions
    try:
        import trade_store as _ts
        raw = _ts.kv_get("vm_report:mainlab_summary.json", None, user_id="_system")
        data = json.loads(raw) if isinstance(raw, str) else raw
        html = cc_actions.main_vs_lab_html(data)
    except Exception as _e:
        import logging
        logging.getLogger("dashboard.command_centre").debug("main vs lab box failed: %s", _e)
        html = cc_actions.main_vs_lab_html(None)
    with st.container(border=True):
        st.markdown(html, unsafe_allow_html=True)


def _render_top(slot, picks, live: dict) -> None:
    with slot:
        _render_action_box(picks, live)
        _render_main_vs_lab()
        _render_open_trades_line()


_sec_tuple = _sector_ranks_tuple()
st.session_state["_sec_ranks_cache"] = _sec_tuple   # share with watchlist
_render_top_picks_section(_cc_vix_r, _sec_tuple)


st.markdown("---")
st.markdown('<div class="t-h1" style="margin:6px 0 4px 0">The market</div>', unsafe_allow_html=True)
# ── Inputs shared by the pulse strip and the hero ───────────────────────────
try:
    _cc_reg = get_regime_snapshot() or {}
except Exception:
    _cc_reg = {}
_cc_label = str(_cc_reg.get("label") or "unknown").lower()
_cc_conf = str(_cc_reg.get("confidence") or "").lower()
_cc_breadth = str((_cc_reg.get("components") or {}).get("breadth", "unknown"))
_cc_breadth_pct = (_cc_reg.get("metrics") or {}).get("pct_above_sma50")
try:
    _cc_idx = {lbl: (px, chg) for lbl, px, chg in _index_strip_data()}
except Exception:
    _cc_idx = {}
try:
    _cc_flows = get_fii_dii_recent()
except Exception:
    _cc_flows = None

_TONE = {"complacency": "amber", "normal": "bull", "elevated": "amber", "fear": "bear", "panic": "bear",
         "trend_up": "bull", "trend_down": "bear", "risk_off": "bear", "range": "amber",
         "broad": "bull", "mixed": "amber", "narrow": "bear"}


def _tinted(text: str, key: str) -> str:
    return f'<span style="color:var(--{_TONE.get(key, "dim")})">{_html.escape(text)}</span>'


def _index_cell(label: str, name: str) -> tuple:
    px_chg = _cc_idx.get(label)
    if not px_chg:
        return (name, "–", "feed unavailable")
    return (name, fmt_inr(px_chg[0], 0), chip_delta(px_chg[1]) + session_label())


def _top_sector_cell() -> tuple:
    from dashboard.shared.breadth_panel import top_sector_cell
    top = top_sector_cell(_cc_idx)
    if not top:
        return ("Top sector", "–", "feed unavailable")
    title, price, chg = top
    return (title, fmt_inr(price, 0), chip_delta(chg) + session_label())


def _pulse_cells() -> list:
    cells = [_index_cell("NIFTY 50", "Nifty 50"), _top_sector_cell()]
    cells.append(("India VIX",
                  f"{_cc_vix_v:.2f}" if isinstance(_cc_vix_v, (int, float)) else "–",
                  _tinted(_cc_vix_r.title() + " zone", _cc_vix_r)
                  if _cc_vix_r != "unknown" else _tinted("Unavailable", "unknown")))
    _bp, _bl, _bsub = _cc_breadth_pct, _cc_breadth, " · Nifty 500 above SMA50"
    if not isinstance(_bp, (int, float)):
        # Regime snapshot has no breadth: use the same bhavcopy breadth the
        # "Market breadth" line below shows, so the tile never contradicts it.
        try:
            from dashboard.shared.breadth_panel import load_breadth as _lb
            _bd = _lb() or {}
        except Exception:
            _bd = {}
        if isinstance(_bd.get("pct_above_50dma"), (int, float)):
            _bp = _bd["pct_above_50dma"]
            _bl = str(_bd.get("breadth_label") or "unknown").lower()
            _bsub = " · NSE stocks above 50DMA"
    cells.append(("Breadth",
                  f"{_bp:.0f}%" if isinstance(_bp, (int, float)) else "–",
                  (_tinted(_bl.title(), _bl) if _bl != "unknown" else "") + _bsub))
    if _cc_flows and _cc_flows.get("fii") is not None:
        _dii = _cc_flows.get("dii")
        cells.append(("FII net · ₹ Cr",
                      f'{"+" if _cc_flows["fii"] >= 0 else "−"}{fmt_inr(abs(_cc_flows["fii"]), 0)}',
                      (f"DII {_dii:+,.0f} · " if _dii is not None else "")
                      + f"5D {_cc_flows['fii_5d']:+,.0f} · {_html.escape(_cc_flows['date'])}"))
    else:
        cells.append(("FII net · ₹ Cr", "–", "no stored flows yet"))
    return cells


st.markdown(gate_strip(_pulse_cells()), unsafe_allow_html=True)
if _cc_vix_r == "unknown":
    # Fail-closed VIX (utils.vix): no reading means the fear filter is closed.
    from utils.vix import unavailable_caption as _vix_unavail
    st.caption(_vix_unavail(_cc_vix_info))


# ── Descriptive posture hero ─────────────────────────────────────────────────
def _posture() -> tuple:
    """(noun, qualifier, tone) describing the tape. Never an instruction."""
    # FIX REGIME-NODATA (replica-test S3): with the regime unknown and no VIX
    # zone the fall-through below said "Mixed — no clear trend", a market read
    # made from no data. Say the feeds are down instead.
    _vix_known = _cc_vix_r in ("complacency", "normal", "elevated", "fear", "panic")
    if _cc_label == "unknown" and not _vix_known:
        return "No read", "market feeds unavailable", "warn"
    if _cc_label == "unknown" and _cc_vix_r == "normal":
        return "Incomplete read", "trend and breadth data unavailable", "warn"
    if _cc_label == "risk_off" or _cc_vix_r in ("fear", "panic"):
        return "Defensive", "volatility elevated", "bad"
    if _cc_label == "trend_down":
        return "Weak", "trend pointing lower", "bad"
    if _cc_vix_r == "complacency":
        return "Complacent", "volatility unusually low", "warn"
    if _cc_label == "trend_up" and _cc_vix_r == "normal":
        return "Constructive", "trend and volatility aligned", "accent"
    if _cc_vix_r == "elevated":
        return "Cautious", "volatility above normal", "warn"
    return "Mixed", "no clear trend", "warn"


def _posture_why() -> str:
    bits = []
    nifty = _cc_idx.get("NIFTY 50")
    if nifty:
        bits.append(f"Nifty 50 at <b>{fmt_inr(nifty[0], 0)}</b> ({nifty[1]:+.2f}% {session_label()}).")
    if _cc_label != "unknown":
        bits.append(f"The regime classifier reads <b>{_cc_label.replace('_', ' ')}</b>"
                    + (f" with {_html.escape(_cc_conf)} confidence." if _cc_conf else "."))
    if isinstance(_cc_vix_v, (int, float)):
        bits.append(f"India VIX {_cc_vix_v:.1f} sits in the {_cc_vix_r} zone.")
    if isinstance(_cc_breadth_pct, (int, float)):
        bits.append(f"{_cc_breadth_pct:.0f}% of Nifty 500 names trade above their 50-day average.")
    if _cc_flows and _cc_flows.get("n_5d"):
        _f5 = _cc_flows["fii_5d"]
        bits.append(f"FIIs were net {'buyers' if _f5 >= 0 else 'sellers'} of "
                    f"₹{fmt_inr(abs(_f5), 0)} Cr over the last {_cc_flows['n_5d']} sessions.")
    if _v2_flag and _cc_label in _cc_bear:
        bits.append("In this regime the momentum pillar scores 5-day reversals instead of trend momentum.")
    return " ".join(bits) or "Market feeds are unavailable right now."


try:
    from dashboard.shared.ui_components import hero_verdict as _hero_verdict
    _pn, _pq, _pt = _posture()
    _mode = ("bear-mode scoring" if (_v2_flag and _cc_label in _cc_bear)
             else ("standard scoring" if _v2_flag else "legacy scoring"))
    st.markdown(
        _hero_verdict(posture=_pn, posture_qualifier=_pq,
                      kicker=("Market posture · regime unavailable · " + _mode if _cc_label == "unknown"
                              else f"Market posture · {_cc_label.replace('_', ' ')} regime · {_mode}"),
                      why=_posture_why(), tone=_pt, wide=True),
        unsafe_allow_html=True,
    )
except Exception as _hv_err:
    import logging
    logging.getLogger("dashboard.command_centre").debug("hero_verdict render failed: %s", _hv_err)


# ── Compact breadth + sector line (full panels live on Markets) ─────────────
# 2026-11-09: the full NSE breadth panel and the sectoral-index heatmap used to
# render here as well as on Markets. Command Centre now shows one line and a
# link; the full breadth panel is on Markets → Breadth & Macro → Breadth and
# the sector heatmap on Markets → Live Ticker.
def _render_market_summary() -> None:
    from dashboard.shared.breadth_panel import load_breadth, summary_line
    from dashboard.shared.nav import nav_to
    _ms1, _ms2 = st.columns([5, 1], vertical_alignment="center")
    _ms1.markdown(
        f'<div class="cc-market-line" style="font-size:16px;line-height:1.5;color:var(--ink-mid)">'
        f'<b style="color:var(--ink)">Market breadth</b> · {summary_line(load_breadth(), _cc_idx)}</div>',
        unsafe_allow_html=True,
    )
    if _ms2.button("📊 Open Markets", key="cc_open_markets", width="stretch",
                   help="Full breadth panel, sector heatmap and FII / DII flows"):
        nav_to("Market Breadth")


try:
    _render_market_summary()
except Exception as _ms_err:
    import logging
    logging.getLogger("dashboard.command_centre").debug("market summary failed: %s", _ms_err)
    st.caption("Market breadth summary unavailable.")


st.markdown("---")

# ── Data health: one-line strip, full table on demand (Task 2.3) — page footer ─────────────
# Read-only aggregation of each provider's own diagnostics; no network here.
try:
    from dashboard.shared.data_health import (
        collect_all_health as _dh_collect, render_data_health_html as _dh_render,
    )
    _dh_checks = _dh_collect()
    _dh_dot = {"stale": "amber", "degraded": "bear"}
    _dh_bad = [c for c in _dh_checks if c.status in _dh_dot]   # only problems earn a line
    _dh_ok = sum(c.status == "healthy" for c in _dh_checks)
    st.markdown(
        '<div class="health-strip"><b>Data health</b>' + ("".join(
            f'<span class="health-item"><span class="health-dot" '
            f'style="background:var(--{_dh_dot[c.status]})"></span>{_html.escape(c.name)} · {c.status}</span>'
            for c in _dh_bad) if _dh_bad else
            f'<span class="health-item">No problems · {_dh_ok} of {len(_dh_checks)} sources checked '
            'this session</span>') + "</div>",
        unsafe_allow_html=True,
    )
    with st.expander("Data health details", expanded=False):
        st.markdown(_dh_render(_dh_checks), unsafe_allow_html=True)
        try:
            from dashboard.shared.cache import get_price_store_status, price_source_caption
            from data.upstox_fetcher import is_configured as _upstox_on
            st.caption(price_source_caption(get_price_store_status(), upstox=_upstox_on()))
        except Exception as _ps_e:
            import logging
            logging.getLogger("dashboard.command_centre").debug("price-store caption skipped: %s", _ps_e)
        if st.session_state.get("_cc_excluded_note"):
            st.caption(st.session_state["_cc_excluded_note"])
except Exception as _dh_err:
    import logging
    logging.getLogger("dashboard.command_centre").debug("data_health strip render failed: %s", _dh_err)

render_sidebar(current="Command Centre")
