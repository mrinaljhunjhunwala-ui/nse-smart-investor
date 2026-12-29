"""alerts/news_evening.py — the evening news and results reader (VM job `news-evening`, after the close).

run(state, today, now=None)
    1. Collect results and board-outcome filings (plus any filing the classifier flags) and recent news
       headlines since the previous session's close, for: the owner's holdings and watchlist, today's top
       TOP_SCORED scorers, stocks down FALL_PCT or more today, and every stock that scored >= SCORE_MIN in
       the last SCORE_DAYS sessions (so a stock is still read after its score drops). Vaguely titled
       filings ("General Updates") are opened and kept when their PDF has a line that matters.
       Capped at MAX_ITEMS; the first three groups go first.
    2. Rate each 🟢 good / ⚪ routine / 🔴 bad with a one-line reason: rule facts first (results
       surprise, filing classifier), then one Claude CLI call for the judgement (owner's Pro login on
       the VM, no API billing). No CLI login = the rule ratings stand.
    3. Save the rows (data/news_log.py), which also feed the "Good news tonight" badge on Tomorrow's
       Watchlist, and send one Telegram digest.
    4. Fill the tracking numbers of earlier rows: next-day open gap, then 5 / 20-session returns vs
       the average stock, shown on the Filings tab. Never raises; nothing here changes a score.
"""
from __future__ import annotations

import datetime as _dt
import email.utils
import time
from typing import Any, Dict, List, Optional

SCORE_MIN = 65
TOP_SCORED = 40
SCORE_DAYS = 20             # sessions a high scorer stays on the reading list
FALL_PCT = -5.0             # a one-day fall this big puts a stock on tonight's list
MAX_PDFS = 40               # vaguely titled filings opened per evening, and the time allowed for them
PDF_SECONDS = 240
DIGEST_LINES = 20           # Telegram rejects very long messages; the rest is on the Filings tab
NEWS_TICKERS = 25           # Google News searches per run (one request each, 1 s apart)
NEWS_PER_TICKER = 2
MAX_ITEMS = 45
TRACK_PER_RUN = 150         # price histories fetched per run for the tracking numbers
STATE_KEY = "news_evening_sent"


def _symbols_scored(day: str) -> List[str]:
    """Bare symbols scored >= SCORE_MIN on `day`, best first."""
    try:
        import trade_store as store
        from utils.sql import read_sql_df
        with store._get_conn() as conn:
            df = read_sql_df(store._q("SELECT ticker, score FROM daily_scores WHERE logged_date = ? AND score >= ?"),
                             conn, params=(day, SCORE_MIN))
        df = df.sort_values("score", ascending=False).head(TOP_SCORED)
        return [str(t).upper().replace(".NS", "") for t in df["ticker"]]
    except Exception as e:                                  # noqa: BLE001
        print(f"[news-evening] daily_scores unreadable: {type(e).__name__}: {e}")
        return []


def _symbols_recent(day: str) -> List[str]:
    """Bare symbols scored >= SCORE_MIN on any of the last SCORE_DAYS logged days up to `day`."""
    try:
        import trade_store as store
        from utils.sql import read_sql_df
        with store._get_conn() as conn:
            df = read_sql_df(store._q(
                "SELECT ticker, MAX(score) AS score FROM daily_scores WHERE score >= ? AND logged_date IN "
                "(SELECT DISTINCT logged_date FROM daily_scores WHERE logged_date <= ? "
                "ORDER BY logged_date DESC LIMIT ?) GROUP BY ticker"), conn, params=(SCORE_MIN, day, SCORE_DAYS))
        df = df.sort_values("score", ascending=False)
        return [str(t).upper().replace(".NS", "") for t in df["ticker"]]
    except Exception as e:                                  # noqa: BLE001
        print(f"[news-evening] recent scores unreadable: {type(e).__name__}: {e}")
        return []


def _symbols_fallen() -> List[str]:
    """Bare symbols down FALL_PCT or more in the latest scan, biggest fall first."""
    try:
        from alerts.catalyst_alerts import _snapshot_rows
        rows = sorted(_snapshot_rows(), key=lambda r: r["ret"])
        return [r["symbol"] for r in rows if r["ret"] <= FALL_PCT]
    except Exception as e:                                  # noqa: BLE001
        print(f"[news-evening] fallers unreadable: {type(e).__name__}: {e}")
        return []


def open_vague(filings: List[Dict[str, Any]], have: set, read=None) -> List[Dict[str, Any]]:
    """The vaguely titled filings whose PDF has a line that matters, with that line as detail / facts.
    At most MAX_PDFS are opened, within PDF_SECONDS. `filings` come in priority order."""
    from analysis.filing_facts import key_line
    if read is None:
        from alerts.filings_enrich import pdf_text as read
    out, opened, start = [], 0, time.monotonic()
    for a in filings:
        url = str(a.get("url") or "")
        if _key(a, "filing") in have or not url.lower().endswith(".pdf"):
            continue
        if opened >= MAX_PDFS or time.monotonic() - start > PDF_SECONDS:
            print("[news-evening] vague filings: limit reached, the rest are not opened tonight")
            break
        opened += 1
        line = key_line(read(url))
        if line:
            out.append({**a, "source": "filing", "is_results": False, "detail": line, "facts": [line]})
    print(f"[news-evening] opened {opened} vaguely titled filing(s), kept {len(out)}")
    return out


def _key(it: Dict[str, Any], source: str) -> str:
    return f"{it['symbol']}|{source}|{it['when']:%Y%m%d%H%M}|{str(it.get('headline'))[:30]}"


def news_day(when: _dt.datetime, holidays) -> str:
    """The session whose close is the base for this item: the same day for news in market hours,
    else the last close before it (its head start shows at the next open)."""
    from alerts.catalyst_alerts import previous_session_close
    if when.weekday() < 5 and when.date().isoformat() not in (holidays or ()) and when.time() < _dt.time(15, 30):
        return when.date().isoformat()
    return previous_session_close(when, holidays).date().isoformat()


def _pub(s: Any) -> Optional[_dt.datetime]:
    try:
        from alerts.catalyst_alerts import IST
        return email.utils.parsedate_to_datetime(str(s)).astimezone(IST)
    except Exception:                                       # noqa: BLE001
        return None


def collect(targets: List[str], since: _dt.datetime, now: _dt.datetime, have: set,
            first: Optional[set] = None) -> List[Dict[str, Any]]:
    """Results / filings / headlines for `targets` in [since, now], not already saved (by key)."""
    from analysis.catalysts import classify_announcement
    from analysis.filing_facts import is_vague
    from data.nse_announcements import _RESULT_CAT, fetch_announcements, fetch_results_filed
    tset, out, vague = set(targets), [], []
    first = tset if first is None else first
    results = {r["symbol"]: r for r in fetch_results_filed(since) if r["symbol"] in tset}
    for r in results.values():
        out.append({**r, "source": "results", "is_results": True})
    for a in fetch_announcements(since, now):
        sym = a.get("symbol")
        if sym not in tset or sym in results:
            continue
        txt = f"{a.get('category')} {a.get('headline')}"
        if _RESULT_CAT.search(txt) or classify_announcement(a.get("category"), a.get("headline"), a.get("detail")):
            out.append({**a, "source": "filing", "is_results": bool(_RESULT_CAT.search(txt)
                                                                     and "result" in txt.lower())})
        elif is_vague(a.get("category")):
            vague.append(a)
    vague.sort(key=lambda a: (a["symbol"] not in first, -a["when"].timestamp()))
    out += open_vague(vague, have)
    try:
        from data.news_feed import fetch_news
        for sym in targets[:NEWS_TICKERS]:
            got = 0
            for n in fetch_news(sym, max_items=8):
                when = _pub(n.get("pub_date"))
                if when is None or not since <= when <= now or got >= NEWS_PER_TICKER:
                    continue
                got += 1
                out.append({"symbol": sym, "when": when, "headline": n.get("title", ""), "detail": "",
                            "category": "", "url": n.get("link", ""), "source": "news", "is_results": False})
            time.sleep(1)
    except Exception as e:                                  # noqa: BLE001
        print(f"[news-evening] headlines skipped: {type(e).__name__}: {e}")
    for it in out:
        it["key"] = _key(it, it["source"])
    # the `first` stocks, then results, filings, headlines; one cap for all
    order = {"results": 0, "filing": 1, "news": 2}
    fresh = [it for it in out if it["key"] not in have]
    if len(fresh) > MAX_ITEMS:
        print(f"[news-evening] {len(fresh) - MAX_ITEMS} item(s) over the cap of {MAX_ITEMS}, not rated")
    return sorted(fresh, key=lambda it: (it["symbol"] not in first, order[it["source"]],
                                         -it["when"].timestamp()))[:MAX_ITEMS]


def rate(items: List[Dict[str, Any]], ask=None) -> bool:
    """Fill rating / reason on each item; True when the Claude CLI gave the judgement."""
    from alerts.catalyst_alerts import _is_lender, _sectors
    from analysis.catalysts import results_surprise
    from analysis.news_rating import PROMPT, judgement_text, parse_judgement, rule_rating
    from data.nse_announcements import fetch_quarterly_figures
    sectors = _sectors()
    for it in items:
        if it["is_results"]:
            try:
                it["surprise"] = results_surprise(fetch_quarterly_figures(it["symbol"]),
                                                  is_lender=_is_lender(sectors.get(it["symbol"])))
            except Exception:                               # noqa: BLE001
                it["surprise"] = None
        it["rating"], it["reason"] = rule_rating(it)
    if ask is None:
        from alerts.filings_enrich import ask_claude as ask
    reply = ask(PROMPT, judgement_text(items), limit=8000, timeout=300) if items else ""
    judged = parse_judgement(reply, len(items))
    for i, it in enumerate(items, 1):
        if i in judged:
            it["rating"], it["reason"] = judged[i][0], judged[i][1] or it["reason"]
    return bool(judged)


def to_row(it: Dict[str, Any], holidays) -> Dict[str, Any]:
    when = it["when"]
    return {"key": it["key"], "date": news_day(when, holidays), "when": when.isoformat(timespec="minutes"),
            "symbol": it["symbol"], "source": it["source"], "rating": it["rating"], "reason": it["reason"],
            "headline": " ".join(str(it.get("headline") or it.get("category") or "").split())[:160],
            "url": str(it.get("url") or ""), "is_results": bool(it["is_results"]),
            "results_date": when.date().isoformat() if it["is_results"] else None}


def digest(rows: List[Dict[str, Any]], h, judged: bool) -> str:
    from analysis.news_rating import EMOJI
    lines = []
    for r in ("good", "bad"):
        for x in (x for x in rows if x["rating"] == r):
            link = f' <a href="{h(x["url"])}">link</a>' if x["url"].startswith("http") else ""
            lines.append(f"{EMOJI[r]} <b>{h(x['symbol'])}</b> {h(x['reason'])}{link}")
    if len(lines) > DIGEST_LINES:
        lines = lines[:DIGEST_LINES] + [f"…and {len(lines) - DIGEST_LINES} more on the Filings tab."]
    routine = sum(x["rating"] == "routine" for x in rows)
    head = "🗞 <b>Tonight's news and results</b> (your stocks, recent high scorers and sharp fallers)"
    tail = [f"⚪ {routine} routine item(s), on the Filings tab."] if routine else []
    note = ("" if judged else "\n<i>Rated by rules only: the AI reader is not logged in on the server.</i>")
    return "\n".join([head, *lines, *tail]) + note + ("\n<i>A reading of the news, not advice. The app tracks "
                                                       "whether good news gives a head start.</i>")


def track(rows: List[Dict[str, Any]], today: _dt.date, fetch=None, closes=None) -> int:
    """Fill base gap / 5d / 20d (stock) and ew_5d / ew_20d (average stock) on rows still missing them."""
    from analysis import verdict_ledger as vl
    from analysis.news_rating import HORIZONS, forward_moves
    from analysis.sector_baskets import equal_weight_return
    todo = [r for r in rows if r.get("date") and r["date"] < today.isoformat()
            and any(r.get(k) is None for k in ("gap_pct", *(f"ret_{h}d" for h in HORIZONS)))
            and (today - _dt.date.fromisoformat(r["date"])).days <= 60]
    todo.sort(key=lambda r: r["date"])              # oldest first, so none waits for ever
    if not todo:
        return 0
    if fetch is None:
        from data.fetcher import fetch_single as fetch
    if closes is None:
        closes = vl.recent_closes(min(_dt.date.fromisoformat(r["date"]) for r in todo))
    bars: Dict[str, Any] = {}
    n = 0
    for r in todo:
        sym = r["symbol"]
        if sym not in bars:
            if len(bars) >= TRACK_PER_RUN:
                continue
            try:
                bars[sym] = fetch(f"{sym}.NS", period="6mo")
            except Exception:                               # noqa: BLE001
                bars[sym] = None
        mv = forward_moves(bars[sym], r["date"])
        for k, v in mv.items():
            if v is not None:
                r[k] = v
        d = _dt.date.fromisoformat(r["date"])
        for h in HORIZONS:
            if r.get(f"ew_{h}d") is None and r.get(f"ret_{h}d") is not None:
                ew = equal_weight_return(closes, d, vl.horizon_target_date(d, h))
                r[f"ew_{h}d"] = None if ew is None else round(ew, 2)
        n += 1
    return n


def run(state: dict, today: str, now: Optional[_dt.datetime] = None) -> int:
    """The evening job. Returns 1 if the digest went out."""
    try:
        from alerts.catalyst_alerts import _holidays, _now, previous_session_close
        from alerts.check_alerts import _h, dispatch
        from alerts.filings_alerts import my_symbols
        from data import news_log
        n = _now(now)
        hol = _holidays()
        rows = news_log.load()
        try:
            tracked = track(rows, n.date())
            print(f"[news-evening] tracking updated on {tracked} earlier row(s)")
        except Exception as e:                              # noqa: BLE001
            print(f"[news-evening] tracking failed: {type(e).__name__}: {e}")
        mine = sorted(my_symbols())
        first = list(dict.fromkeys(mine + _symbols_scored(today) + _symbols_fallen()))
        targets = list(dict.fromkeys(first + _symbols_recent(today)))
        since = previous_session_close(n.replace(hour=15, minute=29), hol)
        items = collect(targets, since, n, {r.get("key") for r in rows}, set(first)) if targets else []
        judged = rate(items) if items else False
        from data.nse_announcements import announcements_failed
        if targets and not items and announcements_failed() and state.get("filings_unchecked_evening") != today:
            if dispatch("📄 <b>Couldn't check filings tonight</b>\nNone of NSE or BSE answered. This is not "
                        "the same as no new filings.", subject="Filings not checked — NSE Smart Investor"):
                state["filings_unchecked_evening"] = today
        new = [to_row(it, hol) for it in items]
        news_log.save(rows + new)
        print(f"[news-evening] {len(targets)} stocks, {len(new)} new item(s) since {since:%d %b %H:%M}, "
              f"judged by {'Claude CLI' if judged else 'rules only'}")
        if not new or state.get(STATE_KEY) == today:
            return 0
        if dispatch(digest(new, _h, judged), subject="Tonight's news — NSE Smart Investor"):
            state[STATE_KEY] = today
            return 1
        return 0
    except Exception as e:                                  # noqa: BLE001
        print(f"[news-evening] failed: {type(e).__name__}: {e}")
        return 0
