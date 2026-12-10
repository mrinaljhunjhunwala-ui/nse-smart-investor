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
    ("pages/watchlist.py", "Tomorrow's Watchlist", "🔭"),
    ("pages/calibration.py", "Verdict Calibration", "🎯"),
    ("pages/paper_trades.py", "Paper Trades", "📒"),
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


def boot(title: str) -> None:
    enable_lab_storage()
    from dashboard.shared.design import apply_design
    apply_design()
    with st.sidebar:
        st.markdown("### 🧪 NSE Lab")
        for path, label, icon in PAGES:
            try:
                st.page_link(path, label=label, icon=icon)
            except Exception:   # page run standalone (tests) has no nav registry
                st.caption(f"{icon} {label}")
    st.title(title)
    st.info(NOTE)


# ── lab scoring (analysis/lab may be absent) ──────────────────────────────────

def lab_modules():
    """(score100, watchlist_rules) or (None, None) when analysis.lab isn't there."""
    try:
        from analysis.lab import score100, watchlist_rules
        return score100, watchlist_rules
    except Exception:
        return None, None


@st.cache_data(ttl=3600, show_spinner=False)
def _histories(tickers: tuple) -> dict:
    from data.fetcher import fetch_single
    out = {}
    for t in tickers:
        try:
            df = fetch_single(t, period="1y")
        except Exception:
            df = None
        if df is not None and not df.empty and "Close" in df:
            out[t] = df
    return out


@st.cache_data(ttl=3600, show_spinner=False)
def lab_scan(level: str = "nifty100") -> dict:
    """Score the universe with the lab score. {"rows": [...], "error": str|None}."""
    score100, rules = lab_modules()
    if score100 is None:
        return {"rows": [], "error": "Lab score not available yet (analysis/lab is missing)."}
    try:
        from data.universe import get_universe
        hist = _histories(tuple(get_universe(level)))
    except Exception as e:
        return {"rows": [], "error": f"Price data unavailable: {type(e).__name__}"}
    if not hist:
        return {"rows": [], "error": "No price data right now (network or data source down)."}
    try:
        rs = score100.cross_sectional_rs({t: df["Close"] for t, df in hist.items()})
    except Exception:
        rs = {}
    rows = []
    for t, df in hist.items():
        try:
            s = score100.score_stock_100(df, rs_pct=rs.get(t))
            buckets = rules.classify(df, s) if rules else []
        except Exception:
            continue
        rows.append({"ticker": t, "price": float(df["Close"].iloc[-1]), "score": s,
                     "buckets": buckets or []})
    rows.sort(key=lambda r: r["score"].get("total", 0), reverse=True)
    return {"rows": rows, "error": None}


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
