"""lab_app/common.py — shared bootstrap + helpers for the experimental lab app.

Every lab page calls boot() first. boot() points this process's storage at
lab-only records so nothing the lab writes can land in the main app's data:
  * SQLite: the file gets a ``lab_`` prefix (trades.db -> lab_trades.db).
  * Postgres: the same DATABASE_URL, but every connection uses the ``lab``
    schema (search_path=lab), so lab tables are separate copies of the main ones.
Nothing in trade_store or the main app changes; only the lab process calls this.
"""
from __future__ import annotations

import datetime as _dt
import os
import sys
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import pandas as pd  # noqa: E402
import streamlit as st  # noqa: E402

import trade_store as _store  # noqa: E402

LAB_SCHEMA = "lab"
LAB_SOURCE = "lab_top_picks"
NOTE = "Experimental lab score — separate from the main app"
PAGES = [
    ("pages/home.py", "Today", "🏠"),
    ("pages/top_picks.py", "Top Picks", "⭐"),
    ("pages/analyze.py", "Analyze", "🔍"),
    ("pages/watchlist.py", "Tomorrow's Watchlist", "🔭"),
    ("pages/calibration.py", "Verdict Calibration", "🎯"),
    ("pages/paper_trades.py", "Paper Trades", "📒"),
    ("pages/experiments.py", "Experiments", "🧫"),
]
# Lab actions -> ledger verdict strings the calibration code already grades.
_LEDGER_VERDICT = {"STRONG BUY": "STRONG BUY", "BUY": "BUY", "WATCH": "WATCH",
                   "AVOID": "AVOID", "SELL": "AVOID"}


def lab_url(url: str | None) -> str | None:
    """Same database, lab schema: add search_path=lab to the connection options."""
    if not url:
        return url
    parts = urlsplit(url)
    q = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != "options"]
    q.append(("options", f"-csearch_path={LAB_SCHEMA}"))
    return urlunsplit(parts._replace(query=urlencode(q)))


def enable_lab_storage() -> None:
    """Route this process's trade_store at lab-only storage. Idempotent."""
    os.environ["LAB_MODE"] = "1"
    d, name = os.path.split(_store._SQLITE_PATH)
    if not name.startswith("lab_"):
        _store._SQLITE_PATH = os.path.join(d, "lab_" + name)
    if not getattr(_store._database_url, "_lab", False):
        main_url = _store._database_url

        def _lab_database_url():
            url = main_url()
            if url:
                _ensure_pg_schema(url)
            return lab_url(url)

        _lab_database_url._lab = True
        _store._database_url = _lab_database_url


_schema_made: set = set()


def _ensure_pg_schema(url: str) -> None:
    """CREATE SCHEMA lab once per URL (search_path=lab fails on a missing schema)."""
    if url in _schema_made:
        return
    import psycopg2
    conn = psycopg2.connect(url)
    try:
        with conn.cursor() as cur:
            cur.execute(f"CREATE SCHEMA IF NOT EXISTS {LAB_SCHEMA}")
        conn.commit()
    finally:
        conn.close()
    _schema_made.add(url)


ANALYZE_KEY = "_lab_analyze"   # the stock the Analyze page opens on
GROUPS = (("🧪 Picks", ("pages/home.py", "pages/top_picks.py", "pages/analyze.py", "pages/watchlist.py")),
          ("📒 Results", ("pages/paper_trades.py", "pages/calibration.py", "pages/experiments.py")))


def boot(title: str, em: str = "", sub: str = "") -> None:
    """Every lab page: lab storage, the main app's theme, the sidebar, then the serif page title."""
    from dashboard.shared.fresh_code import refresh_if_deployed
    if refresh_if_deployed():   # a merge landed: rerun so analysis/lab and friends load the new code
        st.rerun()
    enable_lab_storage()
    from dashboard.shared.design import apply_design
    from lab_app import ui
    apply_design()
    st.markdown(ui.CSS, unsafe_allow_html=True)
    _sidebar()
    note = f"🧪 {NOTE}."
    ui.head(title, em, f"{sub}<br>{note}" if sub else note)
    from lab_app import trade
    trade.show_message()


# On a phone the menu lies over the page and st.page_link does not close it, so a tapped page looked
# like it never opened (owner, 29 Dec 2026). Close it after a menu tap on narrow screens.
_CLOSE_MENU_ON_PHONE = """<script>
(function() {
    const doc = (window.parent && window.parent.document) || document;
    if (doc.__lab_menu_bound) return;
    doc.__lab_menu_bound = true;
    doc.addEventListener('click', function(e) {
        if (doc.documentElement.clientWidth > 768) return;
        if (!e.target.closest('[data-testid="stSidebar"] a, [data-testid="stSidebar"] [class*="st-key-_jump_"] button'))
            return;
        setTimeout(function() {
            const b = doc.querySelector('[data-testid="stSidebarCollapseButton"] button');
            if (b) b.click();
        }, 300);
    }, true);
})();
</script>"""


def _sidebar() -> None:
    try:
        st.html(_CLOSE_MENU_ON_PHONE, unsafe_allow_javascript=True)
    except Exception:   # a convenience only: the page must still draw
        pass
    st.sidebar.title("NSE Lab")
    st.sidebar.markdown("*Experimental 100-point score: paper money only*")
    _jump()
    st.sidebar.markdown("---")
    pages = {p: (label, icon) for p, label, icon in PAGES}
    for group, paths in GROUPS:
        with st.sidebar.expander(group, expanded=True):
            for path in paths:
                label, icon = pages[path]
                try:
                    st.page_link(path, label=label, icon=icon, use_container_width=True)
                except Exception:   # page run standalone (tests) has no nav registry
                    st.caption(f"{icon} {label}")


def _jump() -> None:
    """Sidebar jump box (the main app's command bar, lab-sized): a page name or a scanned stock."""
    q = st.sidebar.text_input("Jump to", key="_lab_jump", placeholder="Page or ticker…",
                              label_visibility="collapsed").strip()
    if len(q) < 2:
        return
    hits = [(f"{icon} {label}", path, None) for path, label, icon in PAGES if q.lower() in label.lower()]
    sym = q.upper().removesuffix(".NS")
    rows = lab_scan().get("rows") or []
    hits += [(f"🔍 {r['ticker'].removesuffix('.NS')} · {float(r['score'].get('total') or 0):.0f}/100",
              "pages/analyze.py", r["ticker"]) for r in rows if r["ticker"].upper().startswith(sym)][:6]
    if not hits:
        st.sidebar.caption("No page or scanned stock matches.")
    for label, path, ticker in hits[:8]:
        if st.sidebar.button(label, key=f"_jump_{path}_{ticker}", use_container_width=True):
            if ticker:
                st.session_state[ANALYZE_KEY] = ticker
            st.switch_page(path)


# ── lab scoring (analysis/lab may be absent) ──────────────────────────────────

def lab_modules():
    """(score100, watchlist_rules) or (None, None) when analysis.lab isn't there."""
    try:
        from analysis.lab import score100, watchlist_rules
        return score100, watchlist_rules
    except Exception:
        return None, None


UNIVERSE = "niftytotalmarket"   # the same ~1,050 names the main app scans
SCAN_KEY = "lab_scan_latest"    # the VM job's scan in lab storage; the pages read it
SCAN_USER = "_system"
SCAN_MAX_AGE_DAYS = 4           # covers a weekend plus a holiday; older -> scan live


@st.cache_data(ttl=3600, show_spinner=False)
def _histories(tickers: tuple) -> dict:
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=16) as ex:   # same pool size as the main app's scan
        frames = list(ex.map(_fetch_one, tickers))
    return {t: df for t, df in zip(tickers, frames) if df is not None}


def _fetch_one(t: str):
    from data.fetcher import fetch_single
    try:
        df = fetch_single(t, period="2y")   # 12-month strength term needs 253+ bars (a year is ~248)
    except Exception:
        return None
    return df if df is not None and not df.empty and "Close" in df else None


def live_scan(level: str = UNIVERSE) -> dict:
    """Fetch and score the universe now. {"rows": [...], "error": str|None}."""
    score100, rules = lab_modules()
    if score100 is None:
        return {"rows": [], "error": "Lab score not available yet (analysis/lab is missing)."}
    try:
        from data.universe import get_sector, get_universe
        hist = _histories(tuple(get_universe(level)))
    except Exception as e:
        return {"rows": [], "error": f"Price data unavailable: {type(e).__name__}"}
    if not hist:
        return {"rows": [], "error": "No price data right now (network or data source down)."}
    closes = {t: df["Close"] for t, df in hist.items()}
    try:
        rs = score100.cross_sectional_rs(closes)
    except Exception:
        rs = {}
    try:
        srs = score100.sector_rs(closes, {t: get_sector(t) for t in closes})
    except Exception:
        srs = {}
    rows = []
    for t, df in hist.items():
        try:
            s = score100.score_stock_100(df, rs_pct=rs.get(t), sector_rs_pct=srs.get(t))
            buckets = rules.classify(df, s) if rules else []
        except Exception:
            continue
        try:   # the steady-rise score's raw ingredient (scripts/lab_daily.add_score3 ranks it)
            smooth = score100.smooth_trend(df["Close"])
        except Exception:
            smooth = None
        try:   # the long-climb score's raw ingredient (scripts/lab_daily.add_climb ranks it)
            climb = score100.climb_per_swing(df["Close"])
        except Exception:
            climb = None
        try:   # the strong-close book's volume yardstick next day (scripts/lab_close_pick.py)
            vol20 = float(df["Volume"].iloc[-20:].mean()) if "Volume" in df else None
            vol20 = vol20 if vol20 and vol20 > 0 else None   # NaN / 0 -> None (kv is JSON)
        except Exception:
            vol20 = None
        rows.append({"ticker": t, "price": float(df["Close"].iloc[-1]), "score": s,
                     "buckets": buckets or [], "smooth": smooth, "climb": climb, "vol20": vol20})
    rows.sort(key=lambda r: r["score"].get("total", 0), reverse=True)
    return {"rows": rows, "error": None}


@st.cache_data(ttl=24 * 3600, show_spinner=False)
def nifty500() -> list:
    """Today's Nifty 500 list (static lists in data/universe.py); [] if unavailable."""
    try:
        from data.universe import get_universe
        return list(get_universe("nifty500"))
    except Exception:
        return []


@st.cache_data(ttl=600, show_spinner=False)
def main_news() -> list:
    """The evening news reader's ratings (data/news_log.py, kv news_ratings) from the MAIN app's storage.
    Read-only: one SELECT on the main table; the lab never writes there. [] when missing or unreadable."""
    from data.news_log import KV_KEY, KV_USER
    rows = main_kv(KV_KEY, KV_USER)
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


def main_scores(day: _dt.date) -> dict:
    """{ticker: main 0-90 score} from the MAIN app's latest all-scored scan (scripts/warm_top_picks.py), only
    when that scan ran on `day` (IST). {} otherwise. Read-only, for the blend book (HIGH_BAR_2026-12)."""
    snap = main_kv("all_scored_snapshot", "_system")
    try:
        gen = pd.Timestamp(snap["generated_at"])
        gen = gen.tz_localize("UTC") if gen.tzinfo is None else gen
        if gen.tz_convert("Asia/Kolkata").date() != day:
            return {}
        return {t: float(d["score"]) for t, d in snap["data"].items()
                if isinstance(d, dict) and isinstance(d.get("score"), (int, float))}
    except Exception:
        return {}


def main_ew(horizon: int = 5) -> dict:
    """{logged_date: equal-weight average-stock % over `horizon` days} from the MAIN app's
    universe_ew_returns (the lab schema never computes it). Read-only; {} when missing or unreadable."""
    from contextlib import closing
    sql = f"SELECT logged_date, ew_ret_{int(horizon)}d FROM {{}}universe_ew_returns"
    try:
        if _store._is_pg():   # the lab connection's search_path is lab: name the main schema
            with _store._get_conn() as conn:
                cur = conn.cursor()
                cur.execute(sql.format("public."))
                rows = cur.fetchall()
        else:
            d, name = os.path.split(_store._SQLITE_PATH)
            path = os.path.join(d, name.removeprefix("lab_"))
            if not os.path.exists(path):
                return {}
            with closing(__import__("sqlite3").connect(f"file:{path}?mode=ro", uri=True)) as conn:
                rows = conn.execute(sql.format("")).fetchall()
        return {str(d)[:10]: v for d, v in rows if v is not None}
    except Exception:
        return {}


def main_kv(key: str, user: str):
    """One kv value from the MAIN app's storage (read-only; the lab never writes there). None when missing."""
    import json
    from contextlib import closing

    KV_KEY, KV_USER = key, user
    sql = "SELECT v FROM {}user_kv WHERE user_id={} AND k={}"
    try:
        if _store._is_pg():   # the lab connection's search_path is lab: name the main schema
            with _store._get_conn() as conn:
                cur = conn.cursor()
                cur.execute(sql.format("public.", "%s", "%s"), (KV_USER, KV_KEY))
                row = cur.fetchone()
        else:
            d, name = os.path.split(_store._SQLITE_PATH)
            path = os.path.join(d, name.removeprefix("lab_"))
            if not os.path.exists(path):
                return None
            with closing(__import__("sqlite3").connect(f"file:{path}?mode=ro", uri=True)) as conn:
                row = conn.execute(sql.format("", "?", "?"), (KV_USER, KV_KEY)).fetchone()
        return json.loads(row[0]) if row and row[0] else None
    except Exception:
        return None


def save_scan(scan: dict, day: _dt.date) -> bool:
    """Keep the job's scan so the pages show it instead of re-scanning ~1,050 stocks."""
    if not scan.get("rows"):
        return False
    return _store.kv_set(SCAN_KEY, {"date": day.isoformat(), "rows": scan["rows"],
                                    "market_falling": scan.get("market_falling")},
                         user_id=SCAN_USER, compact=True)


def saved_scan() -> dict | None:
    """The VM job's latest scan if it is recent enough, else None."""
    try:
        snap = _store.kv_get(SCAN_KEY, None, user_id=SCAN_USER)
        day = _dt.date.fromisoformat(snap["date"])
    except Exception:
        return None
    if not snap.get("rows") or (today_ist() - day).days > SCAN_MAX_AGE_DAYS:
        return None
    return {"rows": snap["rows"], "error": None, "as_of": day.isoformat(),
            "market_falling": snap.get("market_falling")}   # Nifty under its 200-day average (None: unknown)


@st.cache_data(ttl=3600, show_spinner=False)
def lab_scan(level: str = UNIVERSE) -> dict:
    """What the pages show: the job's saved scan when fresh, else a live scan."""
    return saved_scan() or live_scan(level)


def short_day(iso: str | None, none: str = "no recent scan") -> str:
    """'2026-12-11' -> 'Fri 11 Dec'."""
    try:
        return _dt.date.fromisoformat(str(iso)[:10]).strftime("%a %d %b")
    except ValueError:
        return none


def scan_line(scan: dict) -> str:
    """Subtitle words for where the scores come from ('' when unknown)."""
    if not scan.get("as_of"):
        return f"{today()} · live scores"
    return f"{today()} · scores from the {short_day(scan['as_of'])} close, {len(scan.get('rows') or []):,} NSE stocks"


def score_table(rows: list) -> pd.DataFrame:
    recs = []
    for r in rows:
        s, parts = r["score"], r["score"].get("parts", {})
        recs.append({
            "Stock": r["ticker"].replace(".NS", ""), "Price ₹": round(r["price"], 2),
            "Score /100": s.get("total"), "Action": s.get("action"), "Stage": s.get("stage"),
            "Trend": parts.get("trend_stage"), "Rel. strength": parts.get("rel_strength"),
            "Near high": parts.get("high_tight"), "Volume": parts.get("volume"),
            "Momentum": parts.get("momentum"),
            "Why": " · ".join(s.get("reasons", [])[:3]),
        })
    return pd.DataFrame(recs)


# ── company basics (show only; the lab score does not use them) ───────────────

def basics_line(cf, sector) -> str:
    """One plain line of company basics. Banks / NBFCs / insurers: ROE + P/B only (rule 3)."""
    from analysis.fundamentals import analytics as an
    from analysis.lab.fundamentals import yoy as _yoy
    from analysis.sector_classification import classify_sector, shows_roce_and_leverage
    if cf is None or not cf.has_any_data():
        return "No company data"
    ratios = cf.ratios
    roe = an.roe(cf).value
    bits = [f"ROE {roe:.0f}%" if roe is not None else None]
    if not shows_roce_and_leverage(classify_sector(sector, name=cf.company_name)):
        pb = ratios.pb if ratios else None
        bits.append(f"P/B {pb:.1f}" if pb else None)
    else:
        sales, profit = _yoy(cf, "revenue"), _yoy(cf, "net_income")
        de = an.debt_to_equity(cf).value
        pe = ratios.pe if ratios else None
        bits += [f"Sales {sales:+.0f}%" if sales is not None else None,
                 f"Profit {profit:+.0f}%" if profit is not None else None,
                 f"Debt/Equity {de:.1f}" if de is not None else None,
                 f"P/E {pe:.0f}" if pe else None]
    bits = [b for b in bits if b]
    return " · ".join(bits) if bits else "No company data"


@st.cache_data(ttl=24 * 3600, show_spinner=False)
def company_basics(tickers: tuple) -> dict:
    """ticker -> basics line. Yahoo, then Screener.in (throttled), cached a day."""
    from concurrent.futures import ThreadPoolExecutor

    from analysis.fundamentals.service import default_service
    from data.universe import get_sector

    def one(t):
        try:
            return basics_line(default_service().get_fundamentals(t), get_sector(t))
        except Exception:
            return "No company data"
    with ThreadPoolExecutor(max_workers=4) as ex:
        return dict(zip(tickers, ex.map(one, tickers)))


def prices_are_final(scan: dict) -> bool:
    """True when the scan holds the latest session's closing prices, so its picks can be saved as that
    day's calls. In market hours (or before the evening job) the saved scan is still yesterday's."""
    from analysis import verdict_ledger as vl
    day = vl.session_date()
    return day == vl.last_closed_session() and str(scan.get("as_of") or day)[:10] == day.isoformat()


def log_lab_calls(rows: list) -> int:
    """Record the shown picks in the (lab) ledger so Calibration can grade them."""
    from types import SimpleNamespace

    from analysis import verdict_ledger as vl
    n = 0
    for r in rows:
        s = r["score"]
        verdict = _LEDGER_VERDICT.get(str(s.get("action")))
        if not verdict:
            continue
        fv = SimpleNamespace(verdict=verdict, conviction=int(s.get("total") or 0),
                             confidence=None, horizon="short", subsystem_labels={},
                             limiting_gate=None,
                             primary_reason=f"{s.get('action')}: " + "; ".join(s.get("reasons", [])))
        if vl.log_verdict(ticker=r["ticker"], final_verdict=fv, entry_price=r["price"],
                          composite_score=s.get("total"), source=LAB_SOURCE, horizon="short"):
            n += 1
    return n


IST = _dt.timezone(_dt.timedelta(hours=5, minutes=30))


def today_ist() -> _dt.date:
    """Today in India: Streamlit Cloud and the VM run on UTC (showed 10 Dec on 11 Dec IST)."""
    return _dt.datetime.now(IST).date()


def today() -> str:
    return today_ist().strftime("%a %d %b %Y")
