"""
tools/main_vs_lab.py — "Main vs Lab, side by side": the section the nightly calibration
report (reports/calibration/<date>.md) opens with.

The Lab app (lab_app/, Postgres schema ``lab``) is a copy of the main app with a different
0-100 score. It exists to show WHICH APP DOES BETTER, so both are measured the same way,
over the same dates (from the day both apps have results):
  1. BUY + STRONG BUY calls after 1, 5 and 20 days, against Nifty and against the average
     stock (equal-weight scan universe, the main app's universe_ew_returns for both).
     Main: every verdict_ledger source except lab_*; Lab: lab_top_picks in the lab schema.
  2. Tomorrow's Watchlist buy names after 5 days against the average stock, after 0.3% charges
     (analysis/tw_scorecard.buy_vs_avg; owner, 22 Dec 2026: the ±2% hit rate rewarded AVOID calls in a
     falling market). The old hit rate stays as a small column. Main: tomorrow_watchlist; Lab:
     lab_tomorrow_watchlist.
  3. Paper books after charges (before tax): closed trades' average net % and the same
     minus the average stock over each trade's days (lab kv lab_books_daily levels).
     Main: App picks vs My picks (trading.watchlist_at_open.STRATEGY); Lab: each book.
     Plus each Lab book's equity against the average stock since it started.
  4. One line: "Ahead: Main / Lab / too early to say", with the reason and sample sizes.

Read-only: SELECTs only (the ledger's CREATE IF NOT EXISTS is a no-op on existing tables).
No network. Prints Markdown; never raises on missing data (that part says "no data").

Usage:  py tools/main_vs_lab.py [--short-file PATH]   (DATABASE_URL as the app; else local SQLite)
"""
from __future__ import annotations

import datetime as _dt
import os
import sys
from typing import Optional

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import pandas as pd  # noqa: E402

HORIZONS = (1, 5, 20)
BUYS = ("BUY", "STRONG BUY")
MIN_PICKS, MIN_SESSIONS = 30, 10   # below this, a horizon is "too early" for the Ahead line
LEVEL_PP = 0.5                     # a gap under 0.5 points is "level", not a lead
LAB_PREFIX = "lab_"


# ── pure maths (unit-tested) ─────────────────────────────────────────────────

def _num(s) -> pd.Series:
    return pd.to_numeric(s, errors="coerce")


def common_start(*frames) -> Optional[str]:
    """First logged_date on which every frame has rows (the later of the starts)."""
    starts = [str(f["logged_date"].astype(str).min()) for f in frames
              if f is not None and not f.empty and "logged_date" in f.columns]
    return max(starts) if len(starts) == len(frames) else None


def since(df: pd.DataFrame, start: Optional[str]) -> pd.DataFrame:
    if df is None or df.empty or not start:
        return df if df is not None else pd.DataFrame()
    return df[df["logged_date"].astype(str) >= start]


def fill_ew(df: pd.DataFrame, ew: pd.DataFrame) -> pd.DataFrame:
    """Average-stock returns by logged_date from the main app's universe_ew_returns, for rows
    that have none (the lab schema never computes them), so both apps share one benchmark."""
    if df is None or df.empty or ew is None or ew.empty:
        return df
    df = df.copy()
    e = ew.assign(logged_date=ew["logged_date"].astype(str)).drop_duplicates("logged_date").set_index("logged_date")
    key = df["logged_date"].astype(str)
    for h in HORIZONS:
        c = f"ew_ret_{h}d"
        if c in e.columns:
            got = key.map(e[c])
            df[c] = _num(df[c]).fillna(got) if c in df.columns else got
    return df


def buy_stats(ledger: pd.DataFrame) -> dict:
    """{h: {n, sessions, vs_nifty, ahead_nifty, n_ew, vs_avg, ahead_avg}} for BUY + STRONG BUY,
    one pick per (session, ticker). vs_* are mean percentage points; ahead_* are % of picks."""
    from analysis.verdict_ledger import dedupe_picks
    out = {}
    df = ledger if ledger is not None else pd.DataFrame()
    if not df.empty and "verdict" in df.columns:
        df = dedupe_picks(df[df["verdict"].astype(str).str.strip().str.upper().isin(BUYS)])
    for h in HORIZONS:
        ret = _num(df.get(f"ret_{h}d")) if not df.empty else pd.Series(dtype=float)
        settled = df[ret.notna()] if len(ret) else df
        r = _num(settled.get(f"ret_{h}d")) if len(settled) else pd.Series(dtype=float)
        vn = (r - _num(settled.get(f"nifty_ret_{h}d"))).dropna() if len(settled) else r
        va = (r - _num(settled.get(f"ew_ret_{h}d"))).dropna() if len(settled) else r
        out[h] = {"n": int(len(r)),
                  "sessions": int(settled["logged_date"].nunique()) if len(settled) else 0,
                  "vs_nifty": float(vn.mean()) if len(vn) else None,
                  "ahead_nifty": float((vn > 0).mean() * 100) if len(vn) else None,
                  "n_ew": int(len(va)),
                  "vs_avg": float(va.mean()) if len(va) else None,
                  "ahead_avg": float((va > 0).mean() * 100) if len(va) else None}
    return out


def tw_stats(ledger: pd.DataFrame) -> dict:
    """Tomorrow's Watchlist after 5 days: buy names vs the average stock after charges (the headline),
    plus the old ±2% hit rate over every pick (tw_scorecard.follow_through_rate)."""
    from analysis.tw_scorecard import buy_vs_avg, follow_through_rate
    _, n, s = follow_through_rate(ledger)
    s = s or {}
    b = buy_vs_avg(ledger)
    return {"n": n, "hit_rate": s.get("hit_rate"), "buy_n": b["n"], "buy_sessions": b["sessions"],
            "net_vs_avg": b["net_vs_avg"], "beat_pct": b["beat_pct"]}


def trade_stats(trades: pd.DataFrame, daily: dict) -> dict:
    """Closed trades after charges (before tax): {n, open, closed, wins, net_pct, vs_avg, n_vs}.
    vs_avg = net % minus the average stock's move from the day before entry to the exit day."""
    from analysis.lab import costs
    from analysis.lab.book_stats import _before, _on_or_before
    t = trades if trades is not None else pd.DataFrame()
    if t.empty:
        return {"n": 0, "open": 0, "closed": 0, "wins": 0, "net_pct": None, "vs_avg": None, "n_vs": 0}
    closed = t[(t["status"].astype(str) == "CLOSED") & (_num(t["exit_price"]) > 0) & (_num(t["price"]) > 0)]
    nets, vs = [], []
    for _, r in closed.iterrows():
        net = costs.trade_result(float(r["price"]), float(r["exit_price"]), max(1, int(r["quantity"] or 1)))["net_pct"]
        nets.append(net)
        a = _before(daily or {}, str(r["timestamp"])[:10], lambda x: x.get("avg_stock"))
        b = _on_or_before(daily or {}, str(r.get("exit_time") or "")[:10], lambda x: x.get("avg_stock"))
        if a and b:
            vs.append(net - (b / a - 1) * 100)
    return {"n": int(len(t)), "open": int((t["status"].astype(str) == "OPEN").sum()), "closed": len(nets),
            "wins": int(sum(x > 0 for x in nets)), "net_pct": sum(nets) / len(nets) if nets else None,
            "vs_avg": sum(vs) / len(vs) if vs else None, "n_vs": len(vs)}


def book_equity(daily: dict) -> list:
    """[(book_key, equity, since %, average stock since % over the same days, first date)]
    from lab kv lab_books_daily (equity is after charges, before tax)."""
    from analysis.lab.books import CAPITAL
    days = sorted(daily or {})
    if not days:
        return []
    out = []
    for key, eq in sorted((daily[days[-1]].get("books") or {}).items()):
        seen = [d for d in days if (daily[d].get("books") or {}).get(key) is not None]
        l0, l1 = daily[seen[0]].get("avg_stock"), daily[days[-1]].get("avg_stock")
        out.append((key, float(eq), (float(eq) / CAPITAL - 1) * 100,
                    (l1 / l0 - 1) * 100 if l0 and l1 else None, seen[0]))
    return out


def ahead_line(main: dict, lab: dict) -> str:
    """Pick the longest horizon (20d, then 5d) where both apps have MIN_PICKS settled BUY picks
    over MIN_SESSIONS sessions, and compare their mean vs the average stock."""
    for h in (20, 5):
        m, lb = main.get(h, {}), lab.get(h, {})
        if min(m.get("n_ew", 0), lb.get("n_ew", 0)) < MIN_PICKS or \
                min(m.get("sessions", 0), lb.get("sessions", 0)) < MIN_SESSIONS:
            continue
        if m.get("vs_avg") is None or lb.get("vs_avg") is None:
            continue
        gap = m["vs_avg"] - lb["vs_avg"]
        who = "level" if abs(gap) < LEVEL_PP else ("Main" if gap > 0 else "Lab")
        return (f"**Ahead: {who}** — BUY calls after {h} days beat the average stock by "
                f"{m['vs_avg']:+.2f} pts (Main, {m['n_ew']} picks / {m['sessions']} days) vs "
                f"{lb['vs_avg']:+.2f} pts (Lab, {lb['n_ew']} picks / {lb['sessions']} days)"
                + ("; the gap is under 0.5 pts." if who == "level" else "."))
    def so_far(h):
        m, lb = main.get(h, {}), lab.get(h, {})
        return (f"{h}-day so far vs the average stock: Main {_p(m.get('vs_avg'))} pts "
                f"({m.get('n_ew', 0)} picks / {m.get('sessions', 0)} days), Lab {_p(lb.get('vs_avg'))} pts "
                f"({lb.get('n_ew', 0)} picks / {lb.get('sessions', 0)} days)")
    return (f"**Ahead: too early to say** — need {MIN_PICKS}+ settled BUY picks over {MIN_SESSIONS}+ days "
            f"for each app at 5 or 20 days. {so_far(1)}; {so_far(5)}.")


# ── rendering ────────────────────────────────────────────────────────────────

def _p(v, pct: bool = False) -> str:
    return "–" if v is None else (f"{v:.0f}%" if pct else f"{v:+.2f}")


def render(d: dict) -> str:
    start = d.get("start") or "n/a"
    L = ["## Main vs Lab, side by side", "",
         ahead_line(d["buy"]["Main"], d["buy"]["Lab"]), "",
         f"Same dates for both: calls logged from {start}. Points = percentage points; "
         "'avg stock' = equal-weight average of the scanned stocks.", "",
         "### BUY + STRONG BUY calls", "",
         "| App | Days | Picks | vs Nifty | % ahead of Nifty | vs avg stock | % ahead of avg stock |",
         "|---|---|---|---|---|---|---|"]
    for h in HORIZONS:
        for app in ("Main", "Lab"):
            s = d["buy"][app][h]
            L.append(f"| {app} | {h} | {s['n']} ({s['sessions']} days) | {_p(s['vs_nifty'])} | "
                     f"{_p(s['ahead_nifty'], True)} | {_p(s['vs_avg'])} | {_p(s['ahead_avg'], True)} |")
    tw_start = d.get("tw_start") or "n/a"
    L += ["", f"### Tomorrow's Watchlist buy names, 5 days later (from {tw_start})", "",
          "Buy names only, against the average stock after 0.3% charges. The old hit rate (±2%, every pick "
          "including AVOID calls) is in the last column: it mostly follows the market.", "",
          "| App | Buy picks | vs avg stock after charges | % ahead after charges | Old hit rate (all picks) |",
          "|---|---|---|---|---|"]
    for app in ("Main", "Lab"):
        s = d["tw"][app]
        L.append(f"| {app} | {s['buy_n']} ({s['buy_sessions']} days) | {_p(s['net_vs_avg'])} | "
                 f"{_p(s['beat_pct'], True)} | {_p(s['hit_rate'], True)} of {s['n']} |")
    L += ["", "### Paper books after charges (closed trades, before tax)", "",
          "| App | Book | Trades | Open | Closed | Won | Avg net % | vs avg stock |",
          "|---|---|---|---|---|---|---|---|"]
    for app, book, s in d["books"]:
        L.append(f"| {app} | {book} | {s['n']} | {s['open']} | {s['closed']} | {s['wins']} | "
                 f"{_p(s['net_pct'])} | {_p(s['vs_avg'])} ({s['n_vs']}) |")
    if d.get("equity"):
        L += ["", "Lab book equity (₹10 lakh start, open trades at the last close, after charges):", "",
              "| Book | Equity ₹ | Since start | Avg stock same days | Since |", "|---|---|---|---|---|"]
        for key, eq, pct, avg, first in d["equity"]:
            L.append(f"| {key} | {eq:,.0f} | {_p(pct)}% | {_p(avg)}% | {first} |")
    if d.get("notes"):
        L += ["", "Notes: " + "; ".join(d["notes"]) + "."]
    return "\n".join(L)


def _vs_avg_line(app: str, v, n: int) -> str:
    if v is None:
        return f"• {app}: no results yet"
    how = "level" if round(v, 1) == 0 else f"{abs(v):.1f}% {'ahead' if v > 0 else 'behind'}"
    return f"• {app}: {how} ({n} picks)"


def short(d: dict) -> str:
    """The same comparison as a short, spaced Telegram message (owner, 28-29 Dec 2026)."""
    head = ahead_line(d["buy"]["Main"], d["buy"]["Lab"]).split(" — ")[0].replace("**", "")
    buys = [_vs_avg_line(a, d["buy"][a][5]["vs_avg"], d["buy"][a][5]["n_ew"]) for a in ("Main", "Lab")]
    tw = [_vs_avg_line(a, d["tw"][a]["net_vs_avg"], d["tw"][a]["buy_n"]) for a in ("Main", "Lab")]
    return "\n".join(["⚖️ *Main vs Lab*", "Against the average stock, one week after each pick.", "",
                      head, "", "*Buy calls* (before charges)", *buys, "",
                      "*Tomorrow's Watchlist* (after charges)", *tw])


# ── loading (main storage first, then the lab schema) ────────────────────────

def _ledger(source: Optional[str] = None) -> pd.DataFrame:
    from analysis.verdict_ledger import load_ledger
    return load_ledger(source=source, limit=1_000_000)


def _tw(source: str) -> pd.DataFrame:
    from analysis.verdict_ledger import tw_buckets
    df = _ledger(source)
    if not df.empty and "id" in df.columns:
        df["bucket"] = df["id"].map(tw_buckets(df["id"].tolist()))
    return df


def _all_trades() -> pd.DataFrame:
    import trade_store as store
    frames = [store.load_by_account(a) for a in store.list_accounts()]
    frames = [f for f in frames if not f.empty]
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()


def _ew_table() -> pd.DataFrame:
    import trade_store as store
    from analysis.verdict_ledger import ensure_schema
    from utils.sql import read_sql_df
    ensure_schema()
    with store._get_conn() as conn:
        return read_sql_df("SELECT * FROM universe_ew_returns", conn)


def _switch_to_lab() -> None:
    """Point trade_store at the lab schema. The pool is bound to the main URL, so drop it first."""
    import trade_store as store
    from lab_app.common import enable_lab_storage
    pool = getattr(store, "_pg_pool", None)
    if pool is not None:
        pool.closeall()
        store._pg_pool = None
    enable_lab_storage()


def _try(notes: list, what: str, fn, default):
    try:
        return fn()
    except Exception as e:   # one missing table must not sink the whole section
        notes.append(f"{what} unavailable ({type(e).__name__})")
        return default


def collect() -> dict:
    import trade_store as store
    from analysis.lab.book_stats import DAILY_KEY
    from analysis.lab.books import BOOKS
    from trading.watchlist_at_open import STRATEGY
    notes: list = []
    empty = pd.DataFrame()
    main_led = _try(notes, "main ledger", _ledger, empty)
    if not main_led.empty and "source" in main_led.columns:
        main_led = main_led[~main_led["source"].astype(str).str.startswith(LAB_PREFIX)]
    main_tw = _try(notes, "main watchlist", lambda: _tw("tomorrow_watchlist"), empty)
    main_tr = _try(notes, "main trades", _all_trades, empty)
    ew = _try(notes, "average-stock returns", _ew_table, empty)
    _try(notes, "lab storage", _switch_to_lab, None)
    lab_led = _try(notes, "lab ledger", lambda: _ledger("lab_top_picks"), empty)
    lab_tw = _try(notes, "lab watchlist", lambda: _tw("lab_tomorrow_watchlist"), empty)
    lab_tr = _try(notes, "lab trades", _all_trades, empty)
    daily = _try(notes, "lab book equity", lambda: store.kv_get(DAILY_KEY, {}, user_id="_system") or {}, {})

    start = common_start(main_led, lab_led)
    tw_start = common_start(main_tw, lab_tw)
    books, names = [], {b.key: b.name for b in BOOKS}
    if not main_tr.empty:
        app = main_tr["strategy"].astype(str) == STRATEGY
        books += [("Main", "App picks", trade_stats(main_tr[app], daily)),
                  ("Main", "My picks", trade_stats(main_tr[~app], daily))]
    for b in BOOKS:
        g = lab_tr[lab_tr["strategy"].astype(str) == b.strategy] if not lab_tr.empty else lab_tr
        if not g.empty:
            books.append(("Lab", b.name, trade_stats(g, daily)))
    if not daily:
        notes.append("no average-stock levels yet, so 'vs avg stock' for trades is blank")
    return {"start": start, "tw_start": tw_start, "notes": notes,
            "buy": {"Main": buy_stats(fill_ew(since(main_led, start), ew)),
                    "Lab": buy_stats(fill_ew(since(lab_led, start), ew))},
            "tw": {"Main": tw_stats(fill_ew(since(main_tw, tw_start), ew)),
                   "Lab": tw_stats(fill_ew(since(lab_tw, tw_start), ew))},
            "books": books, "equity": [(names.get(k, k), *rest) for k, *rest in book_equity(daily)]}


def summary(d: dict, today: str = "") -> dict:
    """The few numbers Command Centre's small box shows: BUY calls after 5 days against the average
    stock, after charges."""
    from analysis.tw_scorecard import CHARGES
    apps = {}
    for app in ("Main", "Lab"):
        s = d["buy"][app][5]
        apps[app] = {"vs_avg": None if s["vs_avg"] is None else round(s["vs_avg"] - CHARGES, 2),
                     "n": s["n_ew"], "sessions": s["sessions"]}
    early = any(a["n"] < MIN_PICKS or a["sessions"] < MIN_SESSIONS for a in apps.values())
    return {"date": today or _dt.date.today().isoformat(), "start": d.get("start"), "apps": apps,
            "too_early": early}


def main(argv: Optional[list] = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    d = collect()
    opts = dict(zip(args[::2], args[1::2]))   # --json PATH, --short-file PATH
    if "--short-file" in opts:
        with open(opts["--short-file"], "w", encoding="utf-8") as f:
            f.write(short(d))
    if "--json" in opts:
        import json
        with open(opts["--json"], "w", encoding="utf-8") as f:
            json.dump(summary(d), f)
    print(f"<!-- tools/main_vs_lab.py, {_dt.datetime.now():%Y-%m-%d %H:%M} -->")
    print(render(d))
    return 0


if __name__ == "__main__":
    sys.exit(main())
