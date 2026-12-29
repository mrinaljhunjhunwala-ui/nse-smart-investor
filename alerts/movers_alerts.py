"""alerts/movers_alerts.py — intraday movers radar and the holding guard (Telegram).

check_movers_radar(state, today, now=None)
    Every 15-minute market run from 09:45 to 15:25 IST. Only names the owner can act on count
    (owner, 18 Nov): holdings, open paper trades, Tomorrow's Watchlist, Nifty 100; nothing is sent
    when none of them moved. Sends only stocks that newly crossed
    their tier's move threshold since the last message (each symbol once a day), at most 5 per
    market-cap tier plus every bullish name from last evening's Tomorrow's Watchlist (any rank)
    up 4%+. Each line says why it moved (filings / volume, from evidence only) and how similar
    past moves did over the next 5 sessions vs the Nifty. At most RADAR_MAX_MSGS messages a day.
    The day's list is kept in KV ``movers_radar:<date>`` (user "_system") for the dashboard.

check_holding_guard(state, today, now=None)
    For My Portfolio holdings only real trouble: a sharp one-day fall for the stock's tier, a
    negative filing (fraud, auditor exit, regulatory order, ...) or clearly weak results. Once per
    holding per day. Runs regardless of ALERT_HOLDINGS (the routine ±10% / level alerts stay off).

Maths in analysis/movers.py (pure); network in data/nse_movers.py and data/nse_announcements.py.
Both entry points never raise and return the number of messages sent.
"""
from __future__ import annotations

import datetime as _dt
import logging
from typing import Any, Dict, List, Optional

_log = logging.getLogger("alerts.movers_alerts")
IST = _dt.timezone(_dt.timedelta(hours=5, minutes=30))
KV_USER = "_system"
EVIDENCE_KEY = "movers_evidence"
RADAR_START = _dt.time(9, 45)
RADAR_END = _dt.time(15, 25)
RADAR_MAX_MSGS = 6
# FIX RADAR-PACING (audit 2026-11): one message per 15-minute run spent all 6 by ~11:00 IST
# (17 Nov: "daily cap reached" from 11:30 on), so afternoon moves were never alerted. The same
# 6 are now released one per window; a window's unused message carries forward, and a batch
# with a bullish Tomorrow's Watchlist name is never held back by the pacing (the daily cap
# still applies).
RADAR_WINDOWS = (_dt.time(9, 45), _dt.time(10, 30), _dt.time(11, 30), _dt.time(12, 30),
                 _dt.time(13, 30), _dt.time(14, 30))
RADAR_MAX_ITEMS = 15
TW_MAX_AGE_H = 30            # last evening's Tomorrow's Watchlist is the one that applies today
SCAN_MAX_AGE_H = 3
MSG_CHAR_BUDGET = 3800       # Telegram caps a message at 4096 characters
RADAR_FOOTER = ("<i>Reasons come from filings and volume only. 'Similar past moves' is history, "
                "not a promise. A big up-day is often a poor entry.</i>")
GUARD_FOOTER = ("<i>Only sharp falls (one day, or over 2-3 days), bad filings and clearly bad news "
                "are sent for holdings; ordinary moves stay quiet.</i>")
GUARD_LOG_KEY = "holding_guard_log"     # learning log: every guard hit, graded 5/10/20 sessions later
GUARD_LOG_MAX = 300
NEWS_MAX_AGE_H = 48


def radar_kv_key(day: str) -> str:
    return f"movers_radar:{day}"


def _now(now: Optional[_dt.datetime]) -> _dt.datetime:
    n = now or _dt.datetime.now(IST)
    return n.replace(tzinfo=IST) if n.tzinfo is None else n.astimezone(IST)


def _kv(key: str, user: Optional[str] = KV_USER) -> Any:
    try:
        import trade_store as store
        return store.kv_get(key, None, user_id=user) if user else store.kv_get(key, None)
    except Exception:                                       # noqa: BLE001
        return None


def _kv_set(key: str, value: Any) -> None:
    try:
        import trade_store as store
        store.kv_set(key, value, user_id=KV_USER)
    except Exception as e:                                  # noqa: BLE001
        print(f"[movers] could not store {key}: {type(e).__name__}: {e}")


def _fresh(snap: Any, max_age_h: float) -> Optional[dict]:
    if not (isinstance(snap, dict) and isinstance(snap.get("data"), dict)):
        return None
    try:
        from utils.snapshot_time import snapshot_age_seconds
        age = snapshot_age_seconds(snap.get("generated_at"))
    except Exception:                                       # noqa: BLE001
        return None
    return snap if age is not None and age / 3600 <= max_age_h else None


def _bands() -> Dict[str, str]:
    try:
        from analysis.movers import band_map
        from data.universe import _CONSTITUENTS
        return band_map(_CONSTITUENTS)
    except Exception as e:                                  # noqa: BLE001
        print(f"[movers] index tiers unavailable: {e}")
        return {}


def _events_by_symbol(now: _dt.datetime, days: int = 3) -> Dict[str, List[dict]]:
    try:
        from data.nse_announcements import fetch_announcements
        out: Dict[str, List[dict]] = {}
        for e in fetch_announcements(now - _dt.timedelta(days=days), now) or []:
            if isinstance(e, dict) and e.get("symbol"):
                out.setdefault(str(e["symbol"]).upper().replace(".NS", ""), []).append(e)
        return out
    except Exception as e:                                  # noqa: BLE001
        print(f"[movers] announcements unavailable: {e}")
        return {}


def _score_part(scan: Optional[dict], sym: str) -> str:
    """Model read for the line; BUY only at 70+ with a stop (the alerts' BUY floor)."""
    row = (scan or {}).get("data", {}).get(f"{sym}.NS") if scan else None
    if not isinstance(row, dict) or not row.get("score"):
        return "not in the scan"
    score = float(row.get("score") or 0)
    sl = float(row.get("sl") or 0)
    if "BUY" in str(row.get("action") or "").upper() and score >= 70 and sl > 0:
        return f"score {score:.0f} · BUY, stop ₹{sl:,.2f}"
    return f"score {score:.0f} · WATCH"


def radar_allowance(t: _dt.time) -> int:
    """Messages the radar may have sent by time ``t`` (one per window started so far)."""
    return min(RADAR_MAX_MSGS, sum(1 for w in RADAR_WINDOWS if t >= w))


def radar_action(m: dict) -> str:
    """What to do with a radar mover (owner, 17 Nov: every alert says what to do). The radar
    reports a move already made, so it never says BUY: a big up-day is a poor entry."""
    pct = m.get("pct") or 0.0
    if m.get("held"):
        return f"you hold it: HOLD with your stop; don't add after a {pct:+.1f}% day"
    if m.get("paper"):
        return f"open paper trade: HOLD with its stop; don't add after a {pct:+.1f}% day"
    if m.get("watchlist"):
        label, rank, _ = m["watchlist"]
        return (f"on your watchlist ({label} #{rank}): don't chase {pct:+.1f}%; "
                "buy only if it holds the gain into the close or pulls back")
    return f"no action: large cap, not on your lists, and a {pct:+.1f}% day is a poor entry"


def build_radar(movers: List[dict], *, now: _dt.datetime, reasons: Dict[str, List[str]],
                evidence: Optional[dict], scan: Optional[dict], source: str) -> tuple:
    """(message lines, movers that fit). Movers are added in order while the message stays
    under MSG_CHAR_BUDGET; the rest are left for the next run. The old version trimmed the
    text but the caller still marked every selected mover as sent, so names cut from the
    message were never alerted that day (and a trimmed tier could leave an empty header)."""
    from alerts.check_alerts import _h
    from analysis.movers import BAND_LABEL, chase_lookup, evidence_phrase

    src = "all NSE stocks" if source == "NSE" else "scan universe only (NSE feed down)"
    lines = [f"📡 <b>Movers radar</b> · {now:%H:%M} IST · {src}"]
    kept: List[dict] = []
    band = None
    for m in movers:
        block = []
        if m["band"] != band:
            block.append(f"<b>{BAND_LABEL[m['band']]}</b>")
        tag = " · 💼 you hold it" if m.get("held") else (" · 📂 open paper trade" if m.get("paper") else "")
        if m.get("watchlist"):
            label, rank, _ = m["watchlist"]
            tag += f" · 📋 on Tomorrow's Watchlist #{rank} ({_h(label)})"
        block.append(f"▲ <b>{_h(m['symbol'])}</b> {m['pct']:+.1f}% ₹{m['price']:,.2f}{tag}")
        why = "; ".join(_h(r) for r in (reasons.get(m["symbol"]) or [])[:2]) or "no filing found"
        stats = chase_lookup((evidence or {}).get("table"), m["band"], m["pct"], m.get("vol_ratio"))
        # only what is known: "too few similar moves" and "not in the scan" are left out (28 Dec 2026)
        facts = [x for x in (evidence_phrase(stats), _score_part(scan, m["symbol"]))
                 if "too few" not in x and "not in the scan" not in x]
        block.append("   " + " · ".join([f"why: {why}", *map(_h, facts)]))
        block.append("   → " + _h(radar_action(m)))
        if kept and len("\n".join(lines + block + [RADAR_FOOTER])) > MSG_CHAR_BUDGET:
            break
        lines += block
        kept.append(m)
        band = m["band"]
    lines.append(RADAR_FOOTER)
    return lines, kept


def radar_lines(movers: List[dict], **kw) -> List[str]:
    """Message body only (see build_radar)."""
    return build_radar(movers, **kw)[0]


def check_movers_radar(state: dict, today: str, now: Optional[_dt.datetime] = None) -> int:
    try:
        from alerts.check_alerts import _FORCE_SEND, dispatch
        from analysis import catalysts as C
        from analysis.movers import base_symbol, restrict_to_lists, select_movers, watchlist_ranks
        from data.nse_movers import fetch_gainers

        n = _now(now)
        if not (RADAR_START <= n.time() <= RADAR_END) and not _FORCE_SEND:
            return 0
        sent_msgs = sum(1 for k in state if k.startswith("movers_msg_"))
        if sent_msgs >= RADAR_MAX_MSGS and not _FORCE_SEND:
            print(f"[movers] daily cap of {RADAR_MAX_MSGS} radar messages reached")
            return 0
        scan = _fresh(_kv("all_scored_snapshot"), SCAN_MAX_AGE_H)
        rows = fetch_gainers(scan)
        if not rows:
            print("[movers] no gainers feed (NSE and scan snapshot both unavailable)")
            return 0
        tw = _fresh(_kv("tomorrow_watchlist_snapshot"), TW_MAX_AGE_H)
        ranks = watchlist_ranks(tw["data"]) if tw else {}
        already = [k[len("mover_"):] for k in state if k.startswith("mover_")]
        bands = _bands()
        held = {base_symbol(s) for s in _holdings()}
        paper = {base_symbol(s) for s in _paper_symbols()}
        mine = restrict_to_lists(rows, bands=bands, ranks=ranks, held=held, paper=paper)
        movers = select_movers(mine, bands=bands, ranks=ranks, already=already)[:RADAR_MAX_ITEMS]
        if not movers:
            print(f"[movers] nothing to send: no new mover among your holdings, paper trades, "
                  f"Tomorrow's Watchlist or large caps ({len(rows)} gainers checked)")
            return 0
        for m in movers:
            m["held"] = m["symbol"] in held
            m["paper"] = m["symbol"] in paper
        if (sent_msgs >= radar_allowance(n.time()) and not any(m.get("watchlist") for m in movers)
                and not _FORCE_SEND):
            print(f"[movers] pacing: {sent_msgs} of {RADAR_MAX_MSGS} sent; the next is released at "
                  f"the next window ({len(movers)} mover(s) wait and stay eligible)")
            return 0
        events = _events_by_symbol(n)
        reasons = {m["symbol"]: C.explain_move(m["symbol"], m["pct"], events=events.get(m["symbol"], []),
                                               reaction={"rel_vol": m.get("vol_ratio")})
                   for m in movers}
        evidence = _kv(EVIDENCE_KEY)
        lines, movers = build_radar(movers, now=n, reasons=reasons, evidence=evidence, scan=scan,
                                    source=str(rows[0].get("source") or ""))
        if not dispatch("\n".join(lines), subject="Movers radar"):
            return 0
        for m in movers:
            state[f"mover_{m['symbol']}"] = today
        state[f"movers_msg_{sent_msgs + 1}"] = today
        log = _kv(radar_kv_key(today))
        log = log if isinstance(log, list) else []
        stamp = f"{n:%H:%M}"
        log += [{"time": stamp, "symbol": m["symbol"], "pct": m["pct"], "price": m["price"],
                 "band": m["band"], "watchlist": list(m["watchlist"]) if m.get("watchlist") else None,
                 "vol_ratio": m.get("vol_ratio"), "why": reasons.get(m["symbol"], [])[:2]} for m in movers]
        _kv_set(radar_kv_key(today), log)
        print(f"[movers] sent {len(movers)} mover(s)")
        return 1
    except Exception as e:                                  # noqa: BLE001
        print(f"[movers] radar failed: {type(e).__name__}: {e}")
        return 0


def _where_held() -> Dict[str, List[str]]:
    """{symbol: [portfolio names]} across every portfolio on My Portfolio."""
    try:
        from utils.portfolios import where_held
        return where_held()
    except Exception:                                       # noqa: BLE001
        return {}


def _holdings() -> List[str]:
    return list(_where_held())


def _paper_symbols() -> List[str]:
    """Symbols of open paper trades (trade_store); empty when the store is unreachable."""
    try:
        import trade_store as store
        df = store.fetch_open()
        col = "ticker" if "ticker" in getattr(df, "columns", []) else "symbol"
        return [str(t).upper().replace(".NS", "").replace(".BO", "").strip()
                for t in (df[col].tolist() if df is not None and col in df.columns else []) if t]
    except Exception as e:                                  # noqa: BLE001
        print(f"[movers] open paper trades unavailable: {e}")
        return []


def _past_closes(sym: str, today: str):
    """Daily closes before today (date index), from the cached fetcher; None when unavailable."""
    try:
        from data.fetcher import fetch_single
        c = fetch_single(f"{sym}.NS", period="2y")["Close"].dropna()
        return c[[str(d)[:10] < today for d in c.index]]
    except Exception:                                       # noqa: BLE001
        return None


def _prev_closes(sym: str, today: str) -> List[float]:
    """Daily closes before today, oldest first; [] when unavailable."""
    c = _past_closes(sym, today)
    return [] if c is None else [float(v) for v in c.values[-5:]]


LINE_FLAG_KEY = "guard_line_flagged"     # {symbol: peak} the line was last flagged against
FIRST_SEEN_KEY = "holding_first_seen"    # {symbol: date}: the start for holdings with no buy date


def _holding_starts(today: str) -> Dict[str, str]:
    """{symbol: start date}: the earliest buy date across portfolios, else the first day seen."""
    from utils.portfolios import all_rows, base
    seen = _kv(FIRST_SEEN_KEY) or {}
    out: Dict[str, str] = {}
    for row in all_rows():
        sym, d = base(row.get("ticker")), str(row.get("date_bought") or "")[:10]
        if sym and d and (sym not in out or d < out[sym]):
            out[sym] = d
    held = _holdings()
    new = {s: today for s in held if s not in out and s not in seen}
    if new:
        _kv_set(FIRST_SEEN_KEY, {**seen, **new})
    return {s: out.get(s) or seen.get(s) or new.get(s, today) for s in held}


def line_breaks(today: str) -> Dict[str, str]:
    """Holdings whose last close is under their line to act (8% under the highest close since bought),
    flagged once per peak. {symbol: plain-words reason}."""
    from analysis.holding_review import LINE_PCT, trailing_line
    from utils.portfolios import is_long_term
    flagged = _kv(LINE_FLAG_KEY) or {}
    where = _where_held()
    out = {}
    for sym, start in _holding_starts(today).items():
        if is_long_term(where.get(sym)):          # Papa: held for years, no trailing line
            continue
        c = _past_closes(sym, today)
        tl = trailing_line(c, start) if c is not None else None
        if not tl or flagged.get(sym) == tl[0] or float(c.iloc[-1]) >= tl[1]:
            continue
        out[sym] = (f"closed ₹{float(c.iloc[-1]):,.2f}, under its {LINE_PCT:.0f}% line ₹{tl[1]:,.2f} "
                    f"(high ₹{tl[0]:,.2f} since {start}), review it")
        flagged[sym] = tl[0]
    if out:
        _kv_set(LINE_FLAG_KEY, flagged)
    return out


def _bad_headlines(sym: str, now: _dt.datetime) -> List[str]:
    """Clearly negative headlines (keyword sentiment) from the last 48 hours; [] on any failure."""
    try:
        from alerts.news_evening import _pub
        from data.news_feed import fetch_news
        from utils.news import _quick_sentiment
        out = []
        for n in fetch_news(sym, max_items=8):
            when, title = _pub(n.get("pub_date")), str(n.get("title") or "").strip()
            if when and (now - when).total_seconds() <= NEWS_MAX_AGE_H * 3600 \
                    and _quick_sentiment(title) == "negative":
                out.append(title[:140])
        return out[:1]
    except Exception:                                       # noqa: BLE001
        return []


def _log_guard_hits(today: str, hits: list, where: Optional[dict] = None) -> None:
    log = _kv(GUARD_LOG_KEY) or []
    for sym, _band, price, why in hits:
        log.append({"date": today, "symbol": sym, "reason": why,
                    "portfolio": " + ".join((where or {}).get(sym) or []),
                    "price": float(price) if price else None})
    _kv_set(GUARD_LOG_KEY, log[-GUARD_LOG_MAX:])


def _grade(entries: list, horizons) -> int:
    """Fill ret_/avg_ fields on entries in place (analysis.movers.grade_guard_hit); count changed."""
    from analysis.lab.book_stats import DAILY_KEY
    from analysis.movers import grade_guard_hit
    from data.fetcher import fetch_single
    daily = _kv(DAILY_KEY) or {}
    avg = {d: r.get("avg_stock") for d, r in daily.items() if isinstance(r, dict) and r.get("avg_stock")}
    closes_by: dict = {}
    n = 0
    for i, e in enumerate(entries):
        if all(e.get(f"ret_{h}") is not None for h in horizons):
            continue
        sym = e.get("symbol")
        if sym not in closes_by:
            try:
                closes_by[sym] = fetch_single(f"{sym}.NS", period="6mo")["Close"]
            except Exception:                               # noqa: BLE001
                closes_by[sym] = None
        g = grade_guard_hit(e, closes_by[sym], avg, horizons)
        n += g != e
        entries[i] = g
    return n


def grade_guard_log() -> int:
    """Fill 5/10/20-session outcomes (after charges, vs the average stock) on the learning log, and
    1/3-month outcomes on the weekly Keep-or-review snapshots."""
    try:
        from analysis.holding_review import GRADE_HORIZONS, WEEKLY_KEY
        from analysis.movers import GUARD_LOG_HORIZONS
        log = _kv(GUARD_LOG_KEY) or []
        n = _grade(log, GUARD_LOG_HORIZONS)
        if n:
            _kv_set(GUARD_LOG_KEY, log)
        from analysis.portfolio_posture import ADVICE_HORIZONS, ADVICE_LOG_KEY
        advice = _kv(ADVICE_LOG_KEY) or {}
        a = _grade(advice.get("entries") or [], ADVICE_HORIZONS)   # edits the entries in place
        if a:
            _kv_set(ADVICE_LOG_KEY, advice)
        n += a
        weekly = _kv(WEEKLY_KEY) or {}
        m = sum(_grade(rows, GRADE_HORIZONS) for rows in weekly.values() if isinstance(rows, list))
        if m:
            _kv_set(WEEKLY_KEY, weekly)
        return n + m
    except Exception as e:                                  # noqa: BLE001
        print(f"[holding-guard] grading failed: {type(e).__name__}: {e}")
        return 0


def sync_broker_holdings() -> List[str]:
    """Make "Mrinal's Holdings" mirror the broker: add new symbols, update quantity and average
    price, drop sold ones. "Papa" is never touched. Skips quietly when the broker is not reachable or
    returns nothing (an empty answer is more often a glitch than a sold-out account)."""
    try:
        from data.angel_fetcher import get_holdings
        broker = get_holdings() or []
    except Exception:                                       # noqa: BLE001
        return []
    if not broker:
        return []
    from utils import portfolios as P
    try:
        rows, added, removed, changed = P.mirror_broker(P.load(strict=True)[P.BROKER], broker)
        saved = bool(added or removed or changed) and P.save(P.BROKER, rows)
    except Exception as e:                                  # noqa: BLE001
        print(f"[holding-sync] skipped, saved holdings unreadable: {type(e).__name__}")
        return []
    if saved:
        print(f"[holding-sync] Angel One: added {added or '-'}, removed {removed or '-'}, "
              f"updated {changed or '-'}")
        return added
    return []


def guard_upkeep(state: dict, today: str) -> None:
    """Once a day: copy new broker holdings into My Portfolio, then grade the learning log."""
    if state.get("guard_upkeep") == today:
        return
    sync_broker_holdings()
    grade_guard_log()
    state["guard_upkeep"] = today


def check_holding_guard(state: dict, today: str, now: Optional[_dt.datetime] = None) -> int:
    try:
        from alerts.check_alerts import _h, dispatch
        from analysis import catalysts as C
        from analysis.movers import BAND_LABEL, cap_band, guard_reason, multi_day_drop

        n = _now(now)
        guard_upkeep(state, today)
        where = _where_held()
        held = [s for s in where if state.get(f"guard_{s}") != today]
        if not held:
            return 0
        bands = _bands()
        events = _events_by_symbol(n, days=1)
        lines_hit = line_breaks(today)
        hits = []
        for sym in held:
            q = None
            try:
                from utils.live_price import get_live_quote
                q = get_live_quote(sym)
            except Exception:                               # noqa: BLE001
                q = None
            pct = q.get("chg_pct") if isinstance(q, dict) else None
            negs, results_score = [], None
            for ev in events.get(sym, []):
                cat = C.classify_announcement(ev.get("category"), ev.get("headline"), ev.get("detail"))
                if cat is None:
                    continue
                if cat.direction < 0:
                    negs.append(cat.label)
                elif cat.kind == "results" and results_score is None:
                    try:
                        from data.nse_announcements import fetch_quarterly_figures
                        s = C.results_surprise(fetch_quarterly_figures(sym))
                        results_score = s.get("score") if s else None
                    except Exception:                       # noqa: BLE001
                        results_score = None
            band = cap_band(sym, bands)
            price = q.get("price") if isinstance(q, dict) else None
            closes = _prev_closes(sym, today)
            multi = multi_day_drop(closes, price or (closes[-1] if closes else None))
            why = guard_reason(pct, band, negative_filings=negs, results_score=results_score,
                               multi_drop=multi, bad_news=_bad_headlines(sym, n))
            if sym in lines_hit:
                why = " · ".join(x for x in (why, lines_hit[sym]) if x)
            if why:
                hits.append((sym, band, price, why))
        if not hits:
            return 0
        lines = [f"⚠️ <b>Holding alert</b> · {n:%H:%M} IST"]
        for sym, band, price, why in hits:
            px = f" ₹{float(price):,.2f}" if price else ""
            pf = " + ".join(where.get(sym) or [])
            lines.append(f"<b>{_h(sym)}</b>{px} · {_h(BAND_LABEL[band])}" + (f" · in {_h(pf)}" if pf else ""))
            lines.append(f"   {_h(why)}")
        lines.append(GUARD_FOOTER)
        if not dispatch("\n".join(lines), subject="Holding alert"):
            return 0
        for sym, *_ in hits:
            state[f"guard_{sym}"] = today
        _log_guard_hits(today, hits, where)
        return 1
    except Exception as e:                                  # noqa: BLE001
        print(f"[holding-guard] failed: {type(e).__name__}: {e}")
        return 0
