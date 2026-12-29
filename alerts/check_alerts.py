"""
alerts/check_alerts.py — Headless market alert checker.

Runs on a schedule (GitHub Actions) during NSE market hours and sends a
Telegram message when:
    1. A custom price alert from data/alerts.csv triggers
       (price crosses above/below a level you defined)
    2. India VIX enters a fear/panic regime
    3. Nifty 50 breaks into a confirmed downtrend

NO Streamlit dependency — pure Python stdlib + the project's headless
data helpers (utils.vix, utils.live_price, data.fetcher). Safe to run in CI.

Credentials (set as GitHub Actions secrets, NEVER committed):
    TELEGRAM_BOT_TOKEN   — from @BotFather
    TELEGRAM_CHAT_ID     — your numeric chat id (from @userinfobot)

De-duplication:
    A small data/alert_state.json records which alerts already fired today,
    so the same alert is not re-sent every run. The GitHub Actions cache
    persists this file between runs.

Exit codes: always 0 (a failed alert check should not fail the workflow).
"""

from __future__ import annotations

import html as _html
import datetime
import json
import re
import logging
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

_log = logging.getLogger("alerts.check_alerts")

# Ensure emoji/Unicode in log output never crash on a non-UTF-8 console (Windows)
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception as _enc_e:
    print(f"[startup] stdout reconfigure skipped: {_enc_e}")

# Make project root importable (script lives in <root>/alerts/)
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from alerts.layout import roomy  # noqa: E402
from analysis.action_labels import action_display_label, verdict_display_label  # noqa: E402
from utils.telegram import bots  # noqa: E402

_ALERTS_CSV  = os.path.join(_ROOT, "data", "alerts.csv")
_STATE_JSON  = os.path.join(_ROOT, "data", "alert_state.json")
_IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))


# ─────────────────────────────────────────────────────────────────────────────
# Telegram
# ─────────────────────────────────────────────────────────────────────────────

def _h(x) -> str:
    """HTML-escape outside text (tickers, sectors, reasons) before it goes into
    a parse_mode=HTML message — a bare & or < makes Telegram reject the send."""
    return _html.escape(str(x), quote=False)


def _plain(text: str) -> str:
    """Strip tags and unescape entities — the plain-text fallback body."""
    return _html.unescape(re.sub(r"<[^>]+>", "", text))


# ── Message copy (owner decision 13 Nov 2026: direct BUY / SELL wording, short) ──
# Line 1: emoji + bold title + time. One line per stock, action word first:
#   "STRONG BUY  <b>PNB</b>  ₹118.40 · stop ₹112.10 · target ₹131.00"
# One short footer at most. Copy only — logic, caps and dedupe keys unchanged.
_FOOTER = "<i>Model output, not a guarantee.</i>"
_MARKET_DOWN = "Market: downtrend — smaller size"


def _now_hm() -> str:
    return f"{datetime.datetime.now(_IST):%H:%M}"


def _rs(x) -> str:
    """₹-formatted number; non-numeric levels (e.g. '~1000') pass through escaped."""
    try:
        return f"₹{float(x):,.2f}"
    except (TypeError, ValueError):
        return _h(x)


_NO_STOP_NOTE = "no stop available"


def _has_stop(stop) -> bool:
    try:
        return float(stop) > 0
    except (TypeError, ValueError):
        return False


def _stock_line(word: str, symbol, price=None, stop=None, target=None, extra: str = "",
                hold: bool = False) -> str:
    """'BUY  <b>SYM</b>  ₹price · stop ₹x · target ₹y' — missing parts dropped.
    hold=True: the hold-till-fade stop, 'stop ₹x (15% below)' (owner, 17 Dec 2026).

    A BUY / STRONG BUY never goes out without a stop (CLAUDE.md rule 1, audit
    2026-11-25 F5): with no usable stop the line reads WATCH with a short
    "no stop available" note, and the downgrade is logged."""
    if word in ("BUY", "STRONG BUY") and not _has_stop(stop):
        _log.warning("alert %s %s has no stop: sent as WATCH", word, symbol)
        print(f"[alerts] {symbol}: {word} with no stop, sent as WATCH")
        word, stop = "WATCH", None
        extra = " · ".join(x for x in (extra, _NO_STOP_NOTE) if x)
    parts = [f"{word}  <b>{_h(symbol)}</b>"]
    head = f"{_rs(price)}" if price not in (None, "") else ""
    tail = [s for s in (head,
                        f"stop {_rs(stop)}" + (" (15% below)" if hold else "") if stop not in (None, "", 0) else "",
                        f"target {_rs(target)}" if target not in (None, "", 0) else "",
                        extra) if s]
    return parts[0] + ("  " + " · ".join(tail) if tail else "")


def send_telegram(text: str, model: bool = False) -> bool:
    """Send an HTML message to Telegram. model=True: the "Model report" bot (scorecards,
    job health), falling back to the main "Market & calls" bot."""
    pairs = bots(model)
    if not pairs:
        print("[telegram] TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID not set — printing instead:")
        print(text)
        return False
    for i, (token, chat_id) in enumerate(pairs):
        if i:
            print("[telegram] model bot failed — sending on the main bot")
        # all(): a lost part counts as not sent, so the alert is retried.
        if all(_tg_post(token, chat_id, part) for part in _tg_parts(text)):
            return True
    return False


_TG_LIMIT = 4000     # Telegram refuses messages over 4,096 characters


def _tg_parts(text: str) -> list:
    """`text` cut between blocks (or lines) into pieces Telegram accepts, so no tag is split."""
    if len(text) <= _TG_LIMIT:
        return [text]
    parts, cur = [], ""
    for block in text.split("\n\n"):
        joined = f"{cur}\n\n{block}" if cur else block
        if len(joined) <= _TG_LIMIT:
            cur = joined
            continue
        if cur:
            parts.append(cur)
        while len(block) > _TG_LIMIT:
            cut = block.rfind("\n", 1, _TG_LIMIT)
            cut = cut if cut > 0 else _TG_LIMIT
            parts.append(block[:cut])
            block = block[cut:].lstrip("\n")
        cur = block
    return parts + ([cur] if cur else [])


def _tg_post(token: str, chat_id: str, text: str) -> bool:
    try:
        url  = f"https://api.telegram.org/bot{token}/sendMessage"
        data = urllib.parse.urlencode({
            "chat_id":    chat_id,
            "text":       text,
            "parse_mode": "HTML",
            "disable_web_page_preview": "true",
        }).encode()
        req = urllib.request.Request(url, data=data)
        with urllib.request.urlopen(req, timeout=15) as r:
            ok = r.status == 200
            print(f"[telegram] sent ({r.status})")
            return ok
    except urllib.error.HTTPError as e:
        if e.code != 400:
            print(f"[telegram] FAILED: {e}")
            return False
        # 400 = Telegram couldn't parse the HTML. Don't lose the alert:
        # resend the same content as plain text.
        print(f"[telegram] HTML rejected ({e}) — resending as plain text")
        try:
            data = urllib.parse.urlencode({
                "chat_id": chat_id, "text": _plain(text),
                "disable_web_page_preview": "true",
            }).encode()
            with urllib.request.urlopen(urllib.request.Request(url, data=data), timeout=15) as r:
                print(f"[telegram] sent as plain text ({r.status})")
                return r.status == 200
        except Exception as e2:
            print(f"[telegram] FAILED: {e2}")
            return False
    except Exception as e:
        print(f"[telegram] FAILED: {e}")
        return False


# ─────────────────────────────────────────────────────────────────────────────
# Gmail (Task 4.1 Q1 answer, added 2026-09-08)
# ─────────────────────────────────────────────────────────────────────────────

def send_gmail(subject: str, body_html: str) -> bool:
    """Send the alert as email via Gmail SMTP. body_html is stripped of
    the HTML tags used for Telegram, since email clients render plain
    text more reliably across mobile / web / desktop."""
    try:
        from utils.alerts_gmail import GmailAlerter
    except ImportError as _ie:
        print(f"[gmail] alerts_gmail import failed: {_ie}")
        return False
    import re as _re
    # Cheap HTML-to-text: strip <b>/<i>/<br>/etc, keep whitespace.
    _plain = _re.sub(r"<[^>]+>", "", body_html)
    _plain = (_plain
              .replace("&amp;", "&")
              .replace("&lt;",  "<")
              .replace("&gt;",  ">")
              .replace("&nbsp;", " "))
    return GmailAlerter().send(subject, _plain)


def _subject_from_message(msg: str, fallback: str) -> str:
    """Derive a subject line from the first non-empty line of the alert
    text, with HTML tags stripped and length-capped. Falls back to the
    channel-level label if the message is empty."""
    import re as _re
    first = ""
    for _ln in msg.splitlines():
        _s = _re.sub(r"<[^>]+>", "", _ln).strip()
        if _s:
            first = _s
            break
    if not first:
        return fallback
    return (first[:120] + "...") if len(first) > 120 else first


def _gmail_configured() -> bool:
    try:
        from utils.alerts_gmail import GmailAlerter
        return not GmailAlerter()._console_only
    except Exception:
        return False


def dispatch(msg: str, *, subject: str = "NSE Smart Investor alert", model: bool = False) -> bool:
    """Fan one alert out to every configured channel. Returns True if at
    least one channel accepted the message (so the de-dup marker gets
    set), False only if BOTH channels failed AND neither was in console-
    fallback mode. Channels that are unconfigured print to console and
    count as delivered locally (matching prior behaviour so a local dev
    run still marks the state file)."""
    msg = roomy(msg)          # one layout for every alert: alerts/layout.py
    _subj = _subject_from_message(msg, fallback=subject)
    _tg_ok    = send_telegram(msg, model=model)
    _gmail_ok = send_gmail(_subj, msg)
    # Name the alert in the run log — "1 alert(s) sent" alone didn't say which.
    print(f"[sent] {_subj} (telegram={'ok' if _tg_ok else 'fail'}, "
          f"gmail={'ok' if _gmail_ok else 'fail'})")
    # Email that is not set up only prints and says True: that is delivery on a laptop with
    # nothing configured, but not when Telegram is set up and refused the message.
    if not _tg_ok and _gmail_ok and bots(model) and not _gmail_configured():
        _gmail_ok = False
    ok = bool(_tg_ok or _gmail_ok)
    if ok:
        _log_sent(_subj, msg)
    return ok


ALERT_LOG_PREFIX = "alerts_sent:"
_ALERT_LOG_MAX = 80


_SNAPSHOT_MEMO: dict = {}


def _snapshot_kv(store, key: str):
    """kv_get of a big scan snapshot, read once per process (these blobs are MBs and
    one alert run asks for them several times). Reads only; failures are not memoised.
    Returns a deep copy so a caller that edits the snapshot cannot affect the next one."""
    import copy
    hit = _SNAPSHOT_MEMO.get(key)
    if hit is None or hit[0] is not store.kv_get:  # a swapped-in reader (tests) never sees old data
        hit = _SNAPSHOT_MEMO[key] = (store.kv_get, store.kv_get(key, user_id="_system"))
    return copy.deepcopy(hit[1])


def _log_sent(subject: str, msg: str) -> None:
    """Append one sent alert to KV alerts_sent:<IST date> (user "_system") so the
    Today page can list everything Telegram received. Never raises."""
    try:
        import trade_store as store
        now = datetime.datetime.now(_IST)
        key = f"{ALERT_LOG_PREFIX}{now:%Y-%m-%d}"
        log = store.kv_get(key, None, user_id="_system")
        log = log if isinstance(log, list) else []
        log.append({"time": f"{now:%H:%M}", "subject": str(subject)[:120],
                    "text": _plain(str(msg or "")).strip()[:3000]})
        store.kv_set(key, log[-_ALERT_LOG_MAX:], user_id="_system")
    except Exception as e:
        print(f"[sent] alert log not saved: {type(e).__name__}: {e}")


# ─────────────────────────────────────────────────────────────────────────────
# De-dup state (per-day)
# ─────────────────────────────────────────────────────────────────────────────

# FIX ALERT-STATE-RACE (audit 2026-11): the state file travels between runs in the
# Actions cache, but market-alerts, market-digest and the warm jobs restore the latest
# cache and save their own, in different concurrency groups. Two overlapping runs
# (market-alerts and the momentum digest both fire at 10:00, 10:30 … 14:30) each started
# from the same file and the last save won, so the other's stamps vanished and movers /
# verdict / VIX alerts or the AM momentum digest went out twice. The state is now also
# kept in KV (shared Postgres) and merged on load and on save, so stamps are unioned.
_STATE_KV_KEY = "alert_state"


def _state_kv_get() -> dict:
    try:
        import trade_store as store
        v = store.kv_get(_STATE_KV_KEY, None, user_id="_system")
        return v if isinstance(v, dict) else {}
    except Exception as e:                                  # noqa: BLE001
        print(f"[state] KV read failed: {type(e).__name__}: {e}")
        return {}


def _latest_day_only(state: dict) -> dict:
    """Entries are stamped with the IST date they fired; keep the newest day only."""
    days = [v for v in state.values() if isinstance(v, str) and len(v) == 10]
    if not days:
        return dict(state)
    newest = max(days)
    return {k: v for k, v in state.items() if v == newest}


def _load_state() -> dict:
    file_state: dict = {}
    try:
        with open(_STATE_JSON, "r", encoding="utf-8") as f:
            file_state = json.load(f)
    except FileNotFoundError:
        pass   # normal on first run — no state file yet
    except Exception as e:
        _log.warning(
            "_load_state: %s exists but is unreadable/corrupt, resetting to empty "
            "state (previously-fired alerts may re-fire today): %s", _STATE_JSON, e
        )
    return {**_state_kv_get(), **(file_state if isinstance(file_state, dict) else {})}


def _save_state(state: dict, merge: bool = True) -> None:
    """Write the file and the KV copy. merge=True unions with what other runs stored in
    KV since this run loaded (only --clear-today writes the state exactly as given)."""
    out = _latest_day_only({**_state_kv_get(), **state}) if merge else dict(state)
    try:
        with open(_STATE_JSON, "w", encoding="utf-8") as f:
            json.dump(out, f, indent=2)
    except Exception as e:
        print(f"[state] could not save: {e}")
    try:
        import trade_store as store
        store.kv_set(_STATE_KV_KEY, out, user_id="_system")
    except Exception as e:                                  # noqa: BLE001
        print(f"[state] KV save failed: {type(e).__name__}: {e}")


# _FORCE_SEND is set to True by main() when --force is on argv. It makes
# _already_fired() always return False AND _mark_fired() a no-op, so a
# manual test run (workflow_dispatch) does not pollute the shared state
# file and thereby starve subsequent scheduled runs of the same bucket.
# Root cause of "scheduled cron produced no email" bug diagnosed via the
# GitHub Actions runs API 2026-09-09: workflow_dispatch runs at 12:58 and
# 13:04 IST stamped momentum_pm=today, then every scheduled fire that
# afternoon saw dedup-set and exited in <1 second silently.
_FORCE_SEND = False


def _already_fired(state: dict, key: str, today: str) -> bool:
    """Dedup check. Prints when it's returning True so scheduled runs that
    silently skip because of dedup show up in the workflow log — before
    this diagnostic print, the "successful 1-second run that sent nothing"
    was indistinguishable from a healthy send in the Actions UI."""
    if _FORCE_SEND:
        # --force bypasses dedup for manual testing so the tester actually
        # sees the alert land in Gmail/Telegram right now.
        return False
    already = state.get(key) == today
    if already:
        print(f"[dedup] '{key}' already fired today ({today}) — skipping this check")
    return already


def _mark_fired(state: dict, key: str, today: str) -> None:
    """Set dedup state. --force is a no-op so manual tests don't leave a
    stamp that later starves the real scheduled fire."""
    if _FORCE_SEND:
        print(f"[dedup] --force is set; NOT marking '{key}' fired "
              "(manual test won't block the real scheduled fire)")
        return
    state[key] = today


def _prune_state(state: dict, today: str) -> dict:
    """Keep only today's entries so the file doesn't grow forever."""
    return {k: v for k, v in state.items() if v == today}


# ─────────────────────────────────────────────────────────────────────────────
# Market hours guard
#
# FIX HOL1: this used to be a hand-rolled weekday+time-of-day check with no
# NSE holiday awareness at all — a real gap given FIX MH2 (see
# dashboard/shared/market_hours.py) already consolidated every OTHER
# market-hours check in the repo onto one canonical, holiday-aware calendar
# specifically because a second, independent implementation like this one
# drifts out of date. Without this fix, check_price_alerts() would run and
# attempt to fetch "live" prices on every NSE holiday that falls on a
# weekday, on a schedule that fires every 15 minutes for ~8 hours.
# ─────────────────────────────────────────────────────────────────────────────

def _is_market_hours() -> bool:
    from dashboard.shared.market_hours import is_market_open
    return is_market_open()


# Morning messages bypass the market-hours guard, so they need their own
# clock: on 2026-09-30 GitHub ran the 09:20 cron at 15:31 and the "morning"
# watchlist went out after the close. A trigger outside the window is dropped.
_SEND_WINDOWS = {
    "morning-digest":     (datetime.time(7, 0),  datetime.time(10, 0)),
    "intraday-watchlist": (datetime.time(9, 15), datetime.time(10, 30)),
    "catalyst-preopen":   (datetime.time(8, 0),  datetime.time(9, 20)),
    "why-moved":          (datetime.time(15, 35), datetime.time(21, 0)),
    "eod-scorecard":      (datetime.time(15, 35), datetime.time(23, 0)),
}


def _in_send_window(mode: str, now: datetime.datetime | None = None) -> bool:
    window = _SEND_WINDOWS.get(mode)
    if window is None:
        return True
    t = (now or datetime.datetime.now(_IST)).astimezone(_IST).time()
    return window[0] <= t < window[1]


# ─────────────────────────────────────────────────────────────────────────────
# Checks
# ─────────────────────────────────────────────────────────────────────────────

def paper_target_exit(price, high, tp):
    """Exit price for a long trade whose target was met, else None.

    At or above the target now: filled at the current price (a gap up fills
    higher). Only the day's high reached it between runs: filled at the target,
    as a resting target order would have been."""
    try:
        tp = float(tp or 0)
    except (TypeError, ValueError):
        return None
    if tp <= 0:
        return None
    if price and float(price) >= tp:
        return float(price)
    if high and float(high) >= tp:
        return tp
    return None


def check_paper_targets(state: dict, today: str) -> int:
    """Watch open delivery (CNC) paper BUY trades even with the app closed: close
    them at the target or at the stop (owner, 21 Dec 2026: stops now close here
    too, so a loss is not found days later), and warn once when a trade has
    fallen halfway to its stop or given back half of a 8%+ gain. One message."""
    if not _is_market_hours():
        return 0
    try:
        import trade_store as store
        from utils.live_price import get_live_prices_batch
        from trading import split_adjust
        day = datetime.date.fromisoformat(today)
        rows = store.fetch_open()
        split = []
        if rows is not None and not rows.empty and not _already_fired(state, "paper_splits", today):
            split = split_adjust.sweep(store, rows.to_dict("records"), day)
            _mark_fired(state, "paper_splits", today)
            rows = store.fetch_open() if split else rows
    except Exception as e:
        print(f"[paper] open trades unavailable: {e}")
        return 0
    if rows is None or rows.empty:
        return 0
    recs = [r for r in rows.to_dict("records")
            if str(r.get("action", "BUY")).upper() == "BUY"
            and (float(r.get("tp") or 0) > 0 or float(r.get("sl") or 0) > 0)]
    _types: dict = {}
    for r in recs:
        a = str(r.get("account") or "My Account")
        if a not in _types:
            try:
                _types[a] = str(store.kv_get(f"acct_type:{a}", "CNC") or "CNC").upper()
            except Exception:
                _types[a] = "CNC"
    recs = [r for r in recs if _types.get(str(r.get("account") or "My Account")) != "MIS"]
    if not recs:
        return 0
    try:
        quotes = get_live_prices_batch(sorted({str(r["ticker"]) for r in recs})) or {}
    except Exception as e:
        print(f"[paper] quotes failed: {e}")
        return 0
    def _split_line(sym: str) -> str:
        return (f"✂️ <b>{_h(sym.replace('.NS', ''))}</b>  had a share split or bonus: more shares at a lower "
                "price, same money. The paper trade was updated.")
    lines = [_split_line(s) for s in dict.fromkeys(split)]
    from utils.live_price import recent_enough
    for r in recs:
        q = quotes.get(str(r["ticker"])) or {}
        if not recent_enough(q):
            continue   # never close (or warn) on an old price; the next run tries again
        # The day's high only counts for trades opened before today: a high made
        # before a same-day entry was never reachable by that trade.
        _hi = q.get("high") if str(r.get("timestamp") or "")[:10] < today else None
        _lo = q.get("low") if str(r.get("timestamp") or "")[:10] < today else None
        name = _h(str(r["ticker"]).replace(".NS", ""))
        ep, qty = float(r.get("price") or 0), int(r.get("quantity") or 0)
        if (_hi or _lo) and str(store.kv_get(store.levels_key(int(r["id"]))) or "")[:10] == today:
            _hi = _lo = None   # stop or target changed today: this morning's high / low came before it
        ex = paper_target_exit(q.get("price"), _hi, r.get("tp"))
        word, why = "🎯", f"target ₹{float(r.get('tp') or 0):,.2f} met"
        if ex is None:
            ex = paper_stop_exit(q.get("price"), _lo, r.get("sl"))
            word, why = "🛑", f"stop ₹{float(r.get('sl') or 0):,.2f} hit"
        if ex is None:
            warn = _paper_warning(store, r, q, ep)
            if warn:
                lines.append(f"⚠️ <b>{name}</b>  {warn}")
            continue
        if split_adjust.blocks_exit(store, r, ex, day):
            if store.kv_get(f"splits_applied:{int(r['id'])}"):
                lines.append(_split_line(str(r["ticker"])))
            continue
        try:
            ok = store.close_trade(int(r["id"]), ex, reason=("Target hit" if word == "🎯" else "Stop-loss hit")
                                   + " (alerts job)")
        except Exception as e:
            print(f"[paper] close #{r.get('id')} failed: {e}")
            continue
        if ok:
            pct = (ex / ep - 1) * 100 if ep else 0.0
            lines.append(f"{word} <b>{name}</b>  {why} · "
                         f"closed at ₹{ex:,.2f} · {qty} @ ₹{ep:,.2f} · {pct:+.1f}% (₹{(ex - ep) * qty:+,.0f})")
    if not lines:
        return 0
    print(f"[paper] {len(lines)} paper trade update(s)")
    dispatch("\n".join(["📂 <b>Paper trades update</b>"] + lines),
             subject="Paper trades update — NSE Smart Investor")
    return 1


def check_rebuy_watch(state: dict, today: str) -> int:
    """Once a day from 15:00 (the alert job's last runs): paper BUYs stopped out in the last 30 sessions that have
    recovered (8%+ off the low, back in an uptrend) get one plain-words BUY / WAIT signal on the Paper
    Trades page (trading.rebuy_watch; no Telegram, owner 21 Dec 2026), graded 5/10/20 sessions later.
    Returns 0: nothing is sent."""
    if _already_fired(state, "rebuy_watch", today) or _now_hm() < "15:00":
        return 0
    try:
        import trade_store as store
        from analysis.score import score_stock
        from data.fetcher import fetch_single
        from data.news_feed import fetch_news
        from trading import rebuy_watch as RW
    except Exception as e:
        print(f"[rebuy] import failed: {e}")
        return 0

    def _nifty(day):
        try:
            c = fetch_single("^NSEI", period="6mo")["Close"].dropna()
            c.index = pd_index_days(c.index)
            i = list(c.index).index(day)
            return (float(c.iloc[i]) / float(c.iloc[i - 1]) - 1) * 100 if i > 0 else None
        except Exception:
            return None

    n = RW.run(store, today, bars_fn=lambda tk: fetch_single(tk, period="6mo"), score_fn=score_stock,
               news_fn=lambda tk: [x.get("title", "") for x in fetch_news(tk, max_items=3)], nifty_fn=_nifty)
    _mark_fired(state, "rebuy_watch", today)
    print(f"[rebuy] {n} new re-buy signal(s) recorded")
    return 0


def pd_index_days(idx) -> list:
    """A price index as 'YYYY-MM-DD' strings."""
    import pandas as pd
    return [pd.Timestamp(d).strftime("%Y-%m-%d") for d in idx]


def paper_stop_exit(price, low, sl):
    """Exit price for a long trade whose stop was hit, else None. At or below the
    stop now: filled at the current price (a gap down fills lower). Only the day's
    low reached it between runs: filled at the stop."""
    try:
        sl = float(sl or 0)
    except (TypeError, ValueError):
        return None
    if sl <= 0:
        return None
    if price and float(price) <= sl:
        return float(price)
    if low and float(low) <= sl:
        return sl
    return None


def paper_warning(ep, sl, price, peak):
    """Which early warning an open long trade has earned: 'half' (fallen halfway to
    its stop) or 'giveback' (was up 8%+, has given back half of that gain), else None."""
    if not (ep and price):
        return None
    if sl and float(sl) < ep and price <= ep - (ep - float(sl)) / 2:
        return "half"
    if peak and peak >= ep * 1.08 and price <= ep + (peak - ep) / 2:
        return "giveback"
    return None


def _paper_warning(store, r: dict, q: dict, ep: float):
    """Message for a newly earned warning (each kind once per trade), else None.
    The trade's best price so far is kept in kv so the giveback check survives runs."""
    price = q.get("price")
    try:
        tid = int(r["id"])
        peak_key, seen_key = f"paper_peak:{tid}", f"paper_warned:{tid}"
        peak = max(float(store.kv_get(peak_key, 0) or 0), float(q.get("high") or 0), float(price or 0))
        store.kv_set(peak_key, peak)
        kind = paper_warning(ep, r.get("sl"), float(price or 0), peak)
        seen = list(store.kv_get(seen_key, []) or [])
        if not kind or kind in seen:
            return None
        store.kv_set(seen_key, seen + [kind])
    except Exception as e:
        print(f"[paper] warning check #{r.get('id')} failed: {e}")
        return None
    pct = (float(price) / ep - 1) * 100
    if kind == "half":
        return (f"is halfway to its stop: ₹{float(price):,.2f} ({pct:+.1f}%), stop ₹{float(r['sl']):,.2f}. "
                "Check it in Paper Trades.")
    return (f"was up {(peak / ep - 1) * 100:+.1f}% and has given back half: now ₹{float(price):,.2f} "
            f"({pct:+.1f}%). Consider closing or raising the stop.")


def check_price_alerts(state: dict, today: str) -> int:
    """Read data/alerts.csv, fetch live prices, fire on threshold crossings."""
    sent = 0
    try:
        import csv
        from utils.live_price import get_live_quote
    except Exception as e:
        print(f"[price] import failed: {e}")
        return 0

    rules = []
    try:
        with open(_ALERTS_CSV, newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                if str(row.get("enabled", "1")).strip() in ("0", "false", "False", ""):
                    continue
                rules.append(row)
    except FileNotFoundError:
        print(f"[price] no alerts.csv at {_ALERTS_CSV}")
        return 0
    except Exception as e:
        print(f"[price] could not read alerts.csv: {e}")
        return 0

    for r in rules:
        ticker    = str(r.get("ticker", "")).strip().upper()
        condition = str(r.get("condition", "")).strip().lower()
        try:
            level = float(r.get("level", 0))
        except Exception as _lvl_e:
            print(f"[price] {r.get('ticker','?')}: invalid level '{r.get('level')}' — {_lvl_e}")
            continue
        note = str(r.get("note", "")).strip()
        if not ticker or condition not in ("above", "below") or level <= 0:
            continue

        key = f"price_{ticker}_{condition}_{level:.2f}"
        if _already_fired(state, key, today):
            continue

        q = get_live_quote(ticker)
        if not q or not q.get("price"):
            print(f"[price] {ticker}: no quote")
            continue
        price = float(q["price"])

        hit = (condition == "above" and price >= level) or \
              (condition == "below" and price <= level)
        if not hit:
            continue

        arrow = "🔼" if condition == "above" else "🔽"
        chg   = q.get("chg_pct")
        chg_txt = f"{chg:+.2f}% today" if chg is not None else "change n/a"
        msg = (
            f"{arrow} <b>{_h(ticker)} {condition} ₹{level:,.2f}</b> · {_now_hm()}\n"
            f"Now <b>₹{price:,.2f}</b> ({chg_txt})"
            + (f"\n📝 {_h(note)}" if note else "")
        )
        if dispatch(msg):
            _mark_fired(state, key, today)
            sent += 1
    return sent


# ─────────────────────────────────────────────────────────────────────────────
# Portfolio alerts — derived from the My Portfolio holdings on every run
#
# No list to maintain: holdings are read from the same trade_store KV key the
# My Portfolio page writes, so adds / sells / avg-price edits take effect on
# the next run. Two alerts per holding:
#   * Step move: ±_PF_STEP_PCT from a per-holding reference price. The first
#     sighting only records the reference; each alert re-anchors it to the
#     alert price, so the next alert is the NEXT 10% move, not a repeat.
#   * Cost cross: price crosses the current average buy price, either way.
# References + last cost side persist in KV (_PF_ANCHORS_KEY, user "_system");
# sold holdings are pruned from it.
# ─────────────────────────────────────────────────────────────────────────────

def _holding_alerts_on() -> bool:
    """Holdings alerts (avg-cost, ±10%, levels on holdings) are opt-in since
    2026-10-01 — the user wants alerts on the digest picks, not their holdings.
    Set the repo variable ALERT_HOLDINGS=1 to bring them back."""
    return os.getenv("ALERT_HOLDINGS", "").strip().lower() in ("1", "true", "yes")


_PF_HOLDINGS_KEY = "manual_portfolio_holdings"
_PF_ANCHORS_KEY  = "portfolio_alert_anchors"
_PF_STEP_PCT     = 10.0
_PF_COST_MARGIN_PCT = 1.0


def check_portfolio_alerts(state: dict, today: str) -> int:
    try:
        import trade_store as store
        from utils.live_price import get_live_quote
    except Exception as e:
        print(f"[portfolio] import failed: {e}")
        return 0
    try:
        from utils.portfolios import all_rows
        holdings = all_rows()
        anchors  = store.kv_get(_PF_ANCHORS_KEY, None, user_id="_system") or {}
    except Exception as e:
        print(f"[portfolio] kv read failed: {e}")
        return 0
    if not holdings:
        print("[portfolio] no holdings on the My Portfolio page — nothing to check")
        return 0

    sent, held = 0, set()
    for h in holdings:
        ticker = str(h.get("ticker", "")).upper().replace(".NS", "").replace(".BO", "").strip()
        try:
            avg = float(h.get("avg_buy_price") or 0)
        except (TypeError, ValueError):
            avg = 0.0
        if not ticker or ticker in held:
            continue
        held.add(ticker)
        pf_names = " + ".join(dict.fromkeys(str(x.get("portfolio") or "") for x in holdings
                                            if str(x.get("ticker", "")).upper().replace(".NS", "")
                                            .replace(".BO", "").strip() == ticker))
        q = get_live_quote(ticker)
        if not q or not q.get("price"):
            print(f"[portfolio] {ticker}: no quote")
            continue
        price = float(q["price"])
        chg = q.get("chg_pct", 0.0) or 0.0
        a = anchors.get(ticker)
        if not a or not a.get("ref"):
            anchors[ticker] = {"ref": price, "ref_date": today,
                               "side": ("above" if price >= avg else "below") if avg else None}
            print(f"[portfolio] {ticker}: reference set at {price:.2f}")
            continue

        # 1) Step move from the reference price
        ref = float(a["ref"])
        move = (price / ref - 1) * 100
        if abs(move) >= _PF_STEP_PCT:
            key = f"pf_step_{ticker}_{ref:.2f}"
            if not _already_fired(state, key, today):
                arrow = "🔼" if move > 0 else "🔽"
                msg = (f"{arrow} <b>{_h(ticker)} {move:+.1f}% since ₹{ref:,.2f}</b> · {_now_hm()}\n"
                       f"Now ₹{price:,.2f} ({chg:+.2f}% today) · in {_h(pf_names)} "
                       f"· holding since {a.get('ref_date', '?')} "
                       f"· next alert ±{_PF_STEP_PCT:.0f}%")
                if dispatch(msg):
                    _mark_fired(state, key, today)
                    sent += 1
                    a["ref"], a["ref_date"] = price, today

        # 2) Average-cost cross. A cross only counts once the price is
        # _PF_COST_MARGIN_PCT past the average, and at most one alert per
        # holding per day: on 2026-10-01 ONGC wobbled 21 paise around its
        # average and sent "above" then "below" 15 min apart.
        if avg:
            band = avg * _PF_COST_MARGIN_PCT / 100
            side = ("above" if price >= avg + band else
                    "below" if price <= avg - band else None)
            if not a.get("side"):
                a["side"] = side or ("above" if price >= avg else "below")
            elif side and side != a["side"]:
                a["side"] = side
                key = f"pf_cost_{ticker}"
                if not _already_fired(state, key, today):
                    arrow = "🔼" if side == "above" else "🔽"
                    msg = (f"{arrow} <b>{_h(ticker)} crossed {side} your average cost ₹{avg:,.2f}</b>"
                           f" · {_now_hm()}\n"
                           f"Now ₹{price:,.2f} ({chg:+.2f}% today) · in {_h(pf_names)}")
                    if dispatch(msg):
                        _mark_fired(state, key, today)
                        sent += 1

    for t in [t for t in anchors if t not in held]:
        print(f"[portfolio] {t}: no longer held — dropping its reference")
        anchors.pop(t)
    try:
        store.kv_set(_PF_ANCHORS_KEY, anchors, user_id="_system")
    except Exception as e:
        print(f"[portfolio] kv write failed: {e}")
    return sent


# ─────────────────────────────────────────────────────────────────────────────
# Digest picks through the day — the user follows the suggested stocks, not
# their holdings (2026-10-02). Three messages, all about today's Morning
# Digest names:
#   * Opening update  — first run from 09:30: open, gap, first-15-min range
#   * ±2% moves       — day change from yesterday's close crosses ±2%, once
#                       per direction per stock per day (a stock that falls
#                       2% and then rallies 2% sends both)
#   * Picks recap     — first run from 15:15: move since the scan + day range
# Levels come from analysis/intraday_levels.py and are saved by the 09:20
# watchlist (KV intraday_levels) so later runs reuse the same numbers.
# ─────────────────────────────────────────────────────────────────────────────

_MOVE_PCT = 2.0
_OPENING_FROM = datetime.time(9, 30)
_OPENING_UNTIL = datetime.time(10, 30)
_RECAP_FROM = datetime.time(15, 15)
_LEVELS_KEY = "intraday_levels"


def _base_symbol(t) -> str:
    return str(t or "").upper().replace(".NS", "").replace(".BO", "").strip()


def _today_picks(store, today: str) -> dict | None:
    """Today's saved Morning Digest picks, or None."""
    try:
        morning = store.kv_get(_MORNING_PICKS_KEY, None, user_id="_system")
    except Exception:
        return None
    if isinstance(morning, dict) and morning.get("date") == today and morning.get("buys"):
        return morning
    return None


def _pick_levels(store, base: str, today: str) -> dict | None:
    """The watchlist's saved levels for `base`, else computed from daily bars."""
    try:
        saved = store.kv_get(_LEVELS_KEY, None, user_id="_system")
    except Exception:
        saved = None
    if isinstance(saved, dict) and saved.get("date") == today and base in (saved.get("levels") or {}):
        return saved["levels"][base]
    try:
        import pandas as pd
        from analysis.intraday_levels import daily_levels
        from data.fetcher import fetch_single
        df = fetch_single(f"{base}.NS", period="3mo")
        df = df[pd.to_datetime(df.index).strftime("%Y-%m-%d") < today]
        return daily_levels(df)
    except Exception as e:
        _log.debug("levels for %s failed: %s", base, e)
        return None


def _pick_session(base: str, today: str) -> dict | None:
    """Today's open / high / low / last / opening range from 5-min bars."""
    try:
        from analysis.intraday_levels import session_stats
        from data.fetcher import fetch_intraday
        bars = fetch_intraday(f"{base}.NS", interval="5m", days=1)
        return session_stats(bars, datetime.date.fromisoformat(today))
    except Exception as e:
        _log.debug("session for %s failed: %s", base, e)
        return None


def _quote(base: str) -> dict | None:
    try:
        from utils.live_price import get_live_quote
        q = get_live_quote(base)
    except Exception:
        return None
    return q if q and q.get("price") else None


def check_opening_update(state: dict, today: str, now: datetime.datetime | None = None) -> int:
    key = "opening_update"
    if _already_fired(state, key, today):
        return 0
    now = (now or datetime.datetime.now(_IST)).astimezone(_IST)
    if not (_OPENING_FROM <= now.time() < _OPENING_UNTIL):
        return 0
    try:
        import trade_store as store
        from analysis.intraday_levels import position_vs_levels
    except Exception as e:
        print(f"[opening] import failed: {e}")
        return 0
    morning = _today_picks(store, today)
    if not morning:
        print("[opening] no Morning Digest picks for today — nothing to update")
        return 0

    rows = []
    for b in morning["buys"]:
        base = _base_symbol(b.get("ticker"))
        lv = _pick_levels(store, base, today)
        ss = _pick_session(base, today)
        q = _quote(base)
        price = float(q["price"]) if q else (ss or {}).get("last")
        if not price:
            rows.append(f"<b>{_h(base)}</b> — no price yet")
            continue
        prev = float((q or {}).get("prev_close") or (lv or {}).get("y_close") or 0)
        line = f"<b>{_h(base)}</b>"
        if ss and prev:
            line += f" opened ₹{ss['open']:,.2f} ({(ss['open'] / prev - 1) * 100:+.1f}% vs yesterday)"
        if ss and ss.get("or_high"):
            line += f" · first 15 min ₹{ss['or_low']:,.2f}–₹{ss['or_high']:,.2f}"
        day = f" ({(price / prev - 1) * 100:+.1f}%)" if prev else ""
        rows.append(line + f"\n   Now ₹{price:,.2f}{day}"
                    + (f" · {position_vs_levels(price, lv)}" if lv else ""))

    lines = [f"🔔 <b>Opening update — today's picks</b> · {now:%H:%M}"] + rows
    if dispatch("\n".join(lines), subject="Opening update — NSE Smart Investor"):
        _mark_fired(state, key, today)
        return 1
    return 0


def _pick_stop(b: dict, price=None) -> float:
    """The stop the app shows for this BUY pick: since 17 Dec 2026 the hold-till-fade stop,
    15% under the pick's price (the Top Picks card does the same), 0.0 with no price."""
    from trading.watchlist_at_open import hold_stop
    return hold_stop(price if price is not None else
                     (b.get("price") or b.get("last_price") or b.get("current_price") or b.get("entry")))


def _shown_stop(word: str, b: dict, price=None):
    """(stop, hold): a BUY / STRONG BUY shows the 15% hold stop; WATCH (not a buy) shows none."""
    if word in ("BUY", "STRONG BUY"):
        return _pick_stop(b, price), True
    return None, False


def _under_bar(b: dict):
    """Why a BUY / STRONG BUY pick is under the high bar (score 75+ AND uptrend, owner 17 Dec 2026,
    analysis.high_bar, the same rule as the app's cards), or None when it clears it."""
    from analysis.high_bar import high_bar_reason
    return high_bar_reason(b.get("score"), b.get("lab_stage"), b.get("worst_drop_3d"))


def _bar_word(word: str, b: dict) -> str:
    """The action word after the high bar: a BUY / STRONG BUY under the bar goes out as WATCH."""
    return "WATCH" if word in ("BUY", "STRONG BUY") and _under_bar(b) else word


def _with_hold_line(lines: list, max_lines: int = 15) -> list:
    """The hold-till-fade plan as one line above the footer, while the message stays in 15 lines."""
    from trading.watchlist_at_open import HOLD_ALERT
    return lines[:-1] + [HOLD_ALERT, lines[-1]] if len(lines) < max_lines else lines


def _stop_hit_alert(state: dict, today: str, b: dict, base: str, price: float) -> int:
    """One 'STOP HIT' message the first time a digest BUY trades at or under the
    stop it was sent with (16 Nov: a pick closed 3% under its stop and the day's
    messages only said 'down 2%+ at one point')."""
    stop = _pick_stop(b)
    key = f"stop_{base}"
    if stop <= 0 or price > stop or state.get(key) == today or _FORCE_SEND:
        return 0
    msg = (f"🛑 STOP HIT  <b>{_h(base)}</b>  ₹{price:,.2f} · stop was ₹{stop:,.2f} · {_now_hm()}"
           "\n   This morning's digest BUY is at or under its stop.")
    if dispatch(msg):
        _mark_fired(state, key, today)
        return 1
    return 0


def check_pick_moves(state: dict, today: str) -> int:
    try:
        import trade_store as store
        from analysis.intraday_levels import position_vs_levels
    except Exception as e:
        print(f"[moves] import failed: {e}")
        return 0
    morning = _today_picks(store, today)
    if not morning:
        return 0

    sent = 0
    for b in morning["buys"]:
        base = _base_symbol(b.get("ticker"))
        q = _quote(base)
        if not q:
            print(f"[moves] {base}: no quote")
            continue
        chg = float(q.get("chg_pct") or 0.0)
        price = float(q["price"])
        sent += _stop_hit_alert(state, today, b, base, price)
        if abs(chg) < _MOVE_PCT:
            continue
        direction = "up" if chg > 0 else "down"
        key = f"mv_{direction}_{base}"
        if _already_fired(state, key, today):
            continue
        prev = q.get("prev_close")
        ss = _pick_session(base, today)
        lv = _pick_levels(store, base, today)
        icon = "🟢" if direction == "up" else "🔴"
        msg = f"{icon} <b>{_h(base)} {direction} {abs(chg):.1f}% today</b> · ₹{price:,.2f}"
        if prev:
            msg += f" (yesterday ₹{float(prev):,.2f})"
        msg += f" · {_now_hm()}"
        detail = ["Digest pick"]
        if ss:
            detail.append(f"day range so far ₹{ss['low']:,.2f}–₹{ss['high']:,.2f}")
        if lv:
            detail.append(position_vs_levels(price, lv))
        msg += "\n   " + " · ".join(detail)
        if dispatch(msg):
            _mark_fired(state, key, today)
            sent += 1
    return sent


_VERDICT_ALERT_TIERS = ("STRONG BUY", "BUY")
_VERDICT_MAX_SNAPSHOT_AGE_H = 2      # the warmer refreshes every 45 min in market hours
_VERDICT_MAX_PER_RUN = 3
# Per-day ceiling across all runs. In a rising market the full scan held 70-84
# BUY / STRONG BUY names (9 Nov), and 8 per 15-min run became ~40 messages by
# 10:30 IST. Strongest names go first, so the cap keeps the best reads.
# 17 Nov (owner): ~18 BUY calls by 09:30 on top of the 5 digest picks was more than
# anyone can act on. Now 3 from the opening scan + 2 that turn BUY later = at most 5
# beyond the digest; the rest stay on Top Picks and are graded in the end-of-day check
# only when sent.
_VERDICT_MAX_PER_DAY = 3
# Names that reach BUY at 70+ only after the day's first run get their own
# allowance. On 16 Nov the first run spent the whole day cap on the pre-open
# scan (five of the eight were the digest's own names, sent 30 min earlier), so
# nothing that turned BUY during the session could be sent.
_VERDICT_FRESH_MAX_PER_DAY = 2
_VSEEN, _VFRESH = "vseen_", "vfresh_"
_TOMORROW_MAX_SNAPSHOT_AGE_H = 3             # caps a burst now that the whole scan is read


def _verdict_of(b: dict):
    """(verdict, conviction) for a snapshot pick, computed exactly as the
    dashboard cards do. None if it can't be computed."""
    try:
        from dashboard.shared.pick_freshness import compose_finalverdict_for_card
        fv = compose_finalverdict_for_card(b, tqs=None, log_source=None)
        return str(fv.verdict).upper(), getattr(fv, "conviction", "?")
    except Exception as e:
        print(f"[verdicts] {b.get('ticker')}: verdict failed: {e}")
        return None


def _regime_note() -> str:
    """One short market line, only when it changes the meaning (a down market)."""
    try:
        from analysis.score import _BEAR_REGIMES, _live_regime_label
        lbl = _live_regime_label()
    except Exception:
        return ""
    return _MARKET_DOWN if lbl and str(lbl).lower() in _BEAR_REGIMES else ""


_CHASE_PCT = 2.0     # a delivery entry is fine up to this far above the call price


def _plan_bits(b: dict, price=None) -> list:
    """The trade plan behind a BUY line (owner, 17 Nov: alerts must say what to do): the price
    above which the entry is no longer the one the call was made at. When to sell is the
    message's closing line (_with_hold_line), not repeated under every stock (28 Dec 2026)."""
    def num(x):
        try:
            v = float(x)
            return v if v > 0 else None
        except (TypeError, ValueError):
            return None
    p = num(price if price is not None else (b.get("price") or b.get("last_price")))
    return [f"don't buy above {_rs(round(p * (1 + _CHASE_PCT / 100), 2))}"] if p else []


def _verdict_pick_lines(verdict: str, b: dict, *, reason: bool = True) -> list:
    """'STRONG BUY  <b>PNB</b>  ₹118.40 · stop ₹112.10 · target ₹131.00' + optional reason line."""
    price = b.get("price")
    line = _stock_line(verdict_display_label(verdict), _base_symbol(b.get("ticker")),
                       price if isinstance(price, (int, float)) else None, _pick_stop(b) or None, hold=True)
    sector = (b.get("sector") or "").strip()
    why = f"score {b.get('score')}/90" + (f" ({_h(sector[:30])})" if sector else "")
    if not reason:
        return [f"{line} · score {b.get('score')}/90"]
    return [line, "   " + " · ".join([why] + [_h(x) for x in _plan_bits(b, price)])]


def _format_verdict_alert(verdict: str, b: dict, fv, regime: str, gen_at) -> list:
    lines = _verdict_pick_lines(verdict, b)
    if regime:
        lines.append(_h(regime))
    lines.append(_FOOTER)
    return _with_hold_line(lines)


def check_verdict_alerts(state: dict, today: str) -> int:
    """Telegram/Gmail when a stock in the latest Top Picks scan carries a BUY or
    STRONG BUY verdict — the same verdict the dashboard pick cards show
    (dashboard.shared.pick_freshness.compose_finalverdict_for_card, composite
    score + action + horizon). Once per stock per verdict tier per day; an
    upgrade BUY → STRONG BUY fires again. Descriptive, not advice."""
    try:
        import trade_store as store
        from dashboard.shared.pick_freshness import compose_finalverdict_for_card
        from utils.snapshot_time import snapshot_age_seconds
    except Exception as e:
        print(f"[verdicts] import failed: {e}")
        return 0
    try:
        snap = _snapshot_kv(store, "top_picks_snapshot")
    except Exception as e:
        print(f"[verdicts] kv_get failed: {e}")
        return 0
    if not (snap and isinstance(snap, dict) and isinstance(snap.get("data"), dict)):
        print("[verdicts] no top-picks snapshot")
        return 0
    gen_at = snap.get("generated_at", "unknown")
    _age = snapshot_age_seconds(gen_at)
    if _age is None or _age / 3600 > _VERDICT_MAX_SNAPSHOT_AGE_H:
        print(f"[verdicts] snapshot is stale (generated_at={gen_at}) — skipping")
        return 0

    # The shortlist holds only the top 20 by score; the full scored map
    # (same scan, same generated_at) also carries BUY / STRONG BUY names
    # further down. Read it too so those reach Telegram.
    candidates = list(snap["data"].get("buys") or [])
    seen = {_base_symbol(b.get("ticker")) for b in candidates}
    try:
        full = _snapshot_kv(store, "all_scored_snapshot")
    except Exception as e:
        print(f"[verdicts] all-scored kv_get failed: {e}")
        full = None
    if (full and isinstance(full, dict) and isinstance(full.get("data"), dict)
            and full.get("generated_at") == gen_at):
        for s in full["data"].values():
            if not isinstance(s, dict):
                continue
            if str(s.get("action", "")).upper().replace("_", " ") not in _VERDICT_ALERT_TIERS:
                continue
            base = _base_symbol(s.get("ticker"))
            if base and base not in seen:
                seen.add(base)
                candidates.append(s)

    hits = []
    for b in candidates:
        try:
            fv = compose_finalverdict_for_card(b, tqs=None, log_source=None)
        except Exception as e:
            print(f"[verdicts] {b.get('ticker')}: verdict failed: {e}")
            continue
        verdict = str(getattr(fv, "verdict", "") or "").upper()
        if verdict in _VERDICT_ALERT_TIERS and not _under_bar(b):   # under the bar: not a BUY call
            hits.append((verdict, b, fv))
    # Same call the app shows (audit 2026-11-25 F2): no separate score floor here.
    print(f"[verdicts] {len(hits)} BUY/STRONG BUY in scan at {_snapshot_ist_label(gen_at)}")

    regime = _regime_note()
    # The digest already sent its names as BUY this morning: not news, no slot.
    digest = _today_picks(store, today)
    digest_names = {_base_symbol(b.get("ticker")) for b in (digest or {}).get("buys", [])}
    # First run of the day: every name in the scan is the opening list. A name
    # first seen at 70+ on a later run is fresh and draws on its own allowance.
    first_run = not any(k.startswith(_VSEEN) and v == today for k, v in state.items())
    names = {_base_symbol(h[1].get("ticker")) for h in hits}
    fresh_names = set() if first_run else {
        n for n in names if state.get(_VSEEN + n) != today or state.get(_VFRESH + n) == today}
    if not _FORCE_SEND:
        for n in names:
            state[_VSEEN + n] = today
            if n in fresh_names:
                state[_VFRESH + n] = today

    def _n_sent(fresh: bool) -> int:
        return sum(1 for k, v in state.items() if v == today and k.startswith("verdict_")
                   and (state.get(_VFRESH + k.rsplit("_", 1)[-1]) == today) == fresh)

    left = {False: max(0, _VERDICT_MAX_PER_DAY - _n_sent(False)),
            True: max(0, _VERDICT_FRESH_MAX_PER_DAY - _n_sent(True))}
    batch, capped = [], False
    for verdict, b, fv in sorted(hits, key=lambda h: (_base_symbol(h[1].get("ticker")) not in fresh_names,
                                                      h[0] != "STRONG BUY", -float(h[1].get("score") or 0))):
        base = _base_symbol(b.get("ticker"))
        if base in digest_names:
            continue
        key = f"verdict_{verdict.replace(' ', '_').lower()}_{base}"
        if _already_fired(state, key, today):
            continue
        fresh = base in fresh_names
        if len(batch) >= _VERDICT_MAX_PER_RUN or left[fresh] <= 0:
            capped = True
            continue
        left[fresh] -= 1
        batch.append((key, verdict, b, fv))
    if capped:
        print(f"[verdicts] cap reached ({_VERDICT_MAX_PER_RUN}/run, {_VERDICT_MAX_PER_DAY}/day from the "
              f"opening scan, {_VERDICT_FRESH_MAX_PER_DAY}/day new since the open); the rest are on Top Picks")
    if not batch:
        return 0
    # One Telegram message per run, not one per stock (9 Nov: ~40 separate pings).
    lines = _format_verdict_batch(batch, regime, gen_at, earlier=_earlier_calls(store, today))
    if dispatch("\n".join(lines), subject=f"{len(batch)} new BUY call(s) — NSE Smart Investor"):
        for key, *_ in batch:
            _mark_fired(state, key, today)
        _record_buy_calls(store, today, [(v, b) for _k, v, b, _fv in batch])
        return len(batch)
    return 0


_BUY_CALLS_PREFIX = "buy_calls:"


def _record_buy_calls(store, today: str, calls: list) -> None:
    """Keep each sent BUY call (time, price, stop, target) so the end-of-day scorecard can grade
    it. KV buy_calls:<date>, user _system. Never raises."""
    if _FORCE_SEND:
        return
    try:
        key = _BUY_CALLS_PREFIX + today
        rows = store.kv_get(key, None, user_id="_system")
        rows = rows if isinstance(rows, list) else []
        at = datetime.datetime.now(_IST).strftime("%H:%M")
        for verdict, b in calls:
            rows.append({"symbol": _base_symbol(b.get("ticker")), "verdict": verdict, "time": at,
                         "price": b.get("price"), "sl": b.get("sl"), "tp": b.get("tp"),
                         "score": b.get("score")})
        store.kv_set(key, rows, user_id="_system")
    except Exception as e:                                  # noqa: BLE001
        print(f"[verdicts] could not record today's calls: {e}")


def _earlier_calls(store, today: str, days: int = 5) -> dict:
    """{SYMBOL: (date, price)} of the latest BUY call in the ``days`` calendar days before today
    (KV buy_calls:<date>). 18 Nov: 7 of the day's 10 "new" calls repeated 17 Nov's. Never raises."""
    out: dict = {}
    if store is None:
        return out
    try:
        d0 = datetime.date.fromisoformat(today)
    except ValueError:
        return out
    for i in range(days, 0, -1):                      # oldest first, so the latest call wins
        day = (d0 - datetime.timedelta(days=i)).isoformat()
        try:
            rows = store.kv_get(_BUY_CALLS_PREFIX + day, None, user_id="_system")
        except Exception:                               # noqa: BLE001
            rows = None
        for r in rows if isinstance(rows, list) else []:
            sym = _base_symbol((r or {}).get("symbol"))
            if sym:
                out[sym] = (day, r.get("price"))
    return out


def _format_verdict_batch(batch: list, regime: str, gen_at, earlier: dict | None = None) -> list:
    """One message for a run's new BUY / STRONG BUY calls, strongest first.
    A reason line per stock only while the message stays within 15 lines. A name already
    called BUY in the last few days carries a 'repeat' line with that call's date and price."""
    n = len(batch)
    lines = [f"🟢 <b>{n} new BUY call{'s' if n != 1 else ''}</b> · {_snapshot_ist_label(gen_at).replace(' IST', '')}"]
    if regime:
        lines.append(_h(regime))
    for _key, verdict, b, _fv in batch:
        lines += _verdict_pick_lines(verdict, b, reason=n <= 5)
        prev = (earlier or {}).get(_base_symbol(b.get("ticker")))
        if prev:
            day, px = prev
            try:
                d = datetime.date.fromisoformat(day)
                when = f"{d:%a} {d.day} {d:%b}"
            except ValueError:
                when = day
            at = f" at {_rs(px)}" if isinstance(px, (int, float)) and px > 0 else ""
            lines.append(f"   ↻ repeat: BUY call on {when}{at}, not a new signal")
    lines.append(_FOOTER)
    return _with_hold_line(lines)


def check_picks_recap(state: dict, today: str, now: datetime.datetime | None = None) -> int:
    key = "picks_recap"
    if _already_fired(state, key, today):
        return 0
    now = (now or datetime.datetime.now(_IST)).astimezone(_IST)
    if now.time() < _RECAP_FROM:
        return 0
    try:
        import trade_store as store
    except Exception as e:
        print(f"[recap] import failed: {e}")
        return 0
    morning = _today_picks(store, today)
    if not morning:
        print("[recap] no Morning Digest picks for today — nothing to recap")
        return 0

    rows, moves = [], []
    for b in morning["buys"]:
        base = _base_symbol(b.get("ticker"))
        try:
            ref = float(b.get("price") or b.get("last_price") or 0)
        except (TypeError, ValueError):
            ref = 0.0
        q = _quote(base)
        if not q:
            rows.append(f"<b>{_h(base)}</b> — no live price")
            continue
        price = float(q["price"])
        day = q.get("chg_pct", 0.0) or 0.0
        if ref > 0:
            since = (price / ref - 1) * 100
            moves.append(since)
            rows.append(f"<b>{_h(base)}</b> ₹{ref:,.2f} → <b>₹{price:,.2f}</b> "
                        f"({since:+.1f}% since the scan · {day:+.2f}% today)")
        else:
            rows.append(f"<b>{_h(base)}</b> now <b>₹{price:,.2f}</b> ({day:+.2f}% today)")
        extra = []
        ss = _pick_session(base, today)
        if ss:
            extra.append(f"day range ₹{ss['low']:,.2f}–₹{ss['high']:,.2f}")
        extra += [f"{d} {_MOVE_PCT:g}%+ at one point"
                  for d in ("up", "down") if state.get(f"mv_{d}_{base}") == today]
        stop = _pick_stop(b)
        if stop > 0 and (price <= stop or state.get(f"stop_{base}") == today):
            extra.append(f"STOP HIT (stop ₹{stop:,.2f})")
        if extra:
            rows.append("   " + " · ".join(extra))

    lines = [f"📊 <b>Digest picks today</b> · {now:%H:%M} "
             f"(scan at {_snapshot_ist_label(morning.get('generated_at'))})"]
    lines += rows
    if moves:
        up = sum(m > 0 for m in moves)
        avg_move = round(sum(moves) / len(moves), 1) + 0.0     # + 0.0 turns -0.0 into 0.0
        lines += [f"Average {avg_move:+.1f}% · {up} up / {len(moves) - up} down or flat"]
    if dispatch("\n".join(lines), subject="Digest picks recap — NSE Smart Investor"):
        _mark_fired(state, key, today)
        return 1
    return 0


_EOD_KEY_PREFIX = "eod_scorecard:"


def _nifty_day_pct(today: str) -> float | None:
    """Nifty 50's move today (last close vs the one before), or None if today's bar is missing."""
    try:
        import pandas as pd
        from data.fetcher import fetch_single
        df = fetch_single("^NSEI", period="1mo")
        closes = df["Close"].dropna()
        if len(closes) < 2 or pd.to_datetime(closes.index[-1]).strftime("%Y-%m-%d") != today:
            return None
        return (float(closes.iloc[-1]) / float(closes.iloc[-2]) - 1) * 100
    except Exception as e:                                  # noqa: BLE001
        _log.debug("nifty day move failed: %s", e)
        return None


def _day_prices(base: str, today: str) -> dict:
    """{'close', 'high', 'low'} for today from 5-min bars, else the live quote's price only."""
    ss = _pick_session(base, today) or {}
    close = ss.get("last")
    if not close:
        q = _quote(base) or {}
        close = q.get("price")
    return {"close": close, "high": ss.get("high"), "low": ss.get("low")}


def snapshot_portfolio_values(today: str) -> int:
    """Save today's value of each real portfolio (KV portfolio_value_daily) so the app scorecard can
    compare its change with the average stock from now on. Never raises; returns portfolios saved."""
    try:
        import trade_store as store
        from analysis import app_scorecard as AS
        hold = AS.portfolio_holdings(store.kv_get("portfolios"), store.kv_get(_PF_HOLDINGS_KEY))
        syms = {AS._sym(h) for hs in hold.values() for h in hs if isinstance(h, dict)}
        prices = {s: float((_quote(s) or {}).get("price") or 0) for s in syms if s}
        snap = AS.portfolio_snapshot(hold, {s: p for s, p in prices.items() if p > 0})
        if not snap:
            return 0
        hist = store.kv_get(AS.PORTFOLIO_VALUE_KEY) or {}
        hist[today] = snap
        store.kv_set(AS.PORTFOLIO_VALUE_KEY, hist, compact=True)
        return len(snap)
    except Exception as e:                                  # noqa: BLE001
        print(f"[eod] portfolio value snapshot failed: {e}")
        return 0


def check_eod_scorecard(state: dict, today: str) -> int:
    """After the close: every BUY call the app made today, graded on its first day.

    Three groups: the Delivery Digest picks (price at the 08:43 scan), the BUY calls sent during
    the day (price when sent, from KV buy_calls:<date>), and the Intraday Watchlist levels
    (broke ▲ / ▼, closed where). Day 1 only — the ledger grades the same calls at 5 and 20
    sessions. The graded rows are saved to KV eod_scorecard:<date> for the Today page."""
    key = "eod_scorecard"
    snapshot_portfolio_values(today)   # re-runs just overwrite today's value
    if _already_fired(state, key, today):
        return 0
    try:
        import trade_store as store
        from analysis import calls_scorecard as CS
    except Exception as e:
        print(f"[eod] import failed: {e}")
        return 0
    nifty = _nifty_day_pct(today)
    cache: dict = {}

    def prices(base):
        if base not in cache:
            cache[base] = _day_prices(base, today)
        return cache[base]

    graded = []
    morning = _today_picks(store, today) or {}
    scan_at = _snapshot_ist_label(morning.get("generated_at")).replace(" IST", "") if morning else ""
    for b in (morning.get("buys") or []):
        base = _base_symbol(b.get("ticker"))
        g = CS.grade_call(entry=b.get("price") or b.get("last_price"), stop=b.get("sl"), target=b.get("tp"),
                          nifty_pct=nifty, **prices(base))
        graded.append({**g, "symbol": base, "group": "digest", "when": scan_at,
                       "verdict": str(b.get("action") or "BUY"), "score": b.get("score")})
    try:
        calls = store.kv_get(_BUY_CALLS_PREFIX + today, None, user_id="_system")
    except Exception:
        calls = None
    seen = {c["symbol"] for c in graded}
    for c in calls if isinstance(calls, list) else []:
        base = _base_symbol(c.get("symbol"))
        if not base or base in seen:
            continue
        seen.add(base)
        g = CS.grade_call(entry=c.get("price"), stop=c.get("sl"), target=c.get("tp"),
                          nifty_pct=nifty, **prices(base))
        graded.append({**g, "symbol": base, "group": "buy_call", "when": c.get("time") or "",
                       "verdict": c.get("verdict"), "score": c.get("score")})
    try:
        saved = store.kv_get(_LEVELS_KEY, None, user_id="_system")
    except Exception:
        saved = None
    levels = (saved.get("levels") or {}) if isinstance(saved, dict) and saved.get("date") == today else {}
    lv_graded = {base: CS.grade_levels(lv, **prices(base)) for base, lv in levels.items()}

    if not graded and not lv_graded:
        print("[eod] no BUY calls or watchlist levels today — nothing to grade")
        return 0

    lines = [f"🧾 <b>Today's calls — end-of-day check</b> · {today}",
             "<i>Day 1 only. The same calls are graded again at 5 and 20 sessions "
             "(Friday report card).</i>"]
    for group, title in (("digest", "☀️ Delivery Digest picks"), ("buy_call", "🟢 BUY calls during the day")):
        rows = [g for g in graded if g["group"] == group]
        if not rows:
            continue
        lines.append(f"<b>{title}</b>")
        rows.sort(key=lambda g: -(g["pct"] if g["pct"] is not None else -1e9))
        lines += [_h(CS.call_line(g["symbol"], g, when=g["when"] if group == "buy_call" else ""))
                  for g in rows]
    summary = CS.summarize(graded, nifty)
    if graded:
        lines.append("<b>All BUY calls:</b> " + _h(CS.summary_line(summary)))
    if lv_graded:
        lines.append("<b>⚡ Intraday Watchlist levels</b>")
        lines += [_h(CS.levels_line(base, g)) for base, g in lv_graded.items()]
    lines.append(_FOOTER)

    try:
        store.kv_set(_EOD_KEY_PREFIX + today,
                     {"date": today, "nifty_pct": nifty, "summary": summary,
                      "calls": CS.scorecard_rows(graded),
                      "levels": [{"symbol": b, **g} for b, g in lv_graded.items()]},
                     user_id="_system")
    except Exception as e:                                  # noqa: BLE001
        print(f"[eod] could not save the scorecard: {e}")
    if dispatch("\n".join(lines), subject="Today's calls — end-of-day check", model=True):
        _mark_fired(state, key, today)
        return 1
    return 0


def check_vix_regime(state: dict, today: str) -> int:
    """Alert when India VIX is in a fear/panic regime."""
    try:
        from utils.vix import get_india_vix_regime
        info = get_india_vix_regime()
    except Exception as e:
        print(f"[vix] failed: {e}")
        return 0

    regime = str(info.get("regime", "unknown")).lower()
    vix    = info.get("vix")
    if regime == "unknown":
        # Fail-closed VIX (utils.vix): an outage is reported once a day,
        # not read as a calm market.
        key = "vix_unavailable"
        if _already_fired(state, key, today):
            return 0
        msg = (f"⚪ <b>India VIX unavailable</b> · {_now_hm()}\n"
               f"{_h(info.get('reason') or 'No reading from NSE / Yahoo')} — VIX filter treated as closed.")
        if dispatch(msg):
            _mark_fired(state, key, today)
            return 1
        return 0
    if regime not in ("fear", "panic"):
        return 0

    key = f"vix_{regime}"
    if _already_fired(state, key, today):
        return 0

    icon = "🚨" if regime == "panic" else "🔴"
    msg = (
        f"{icon} <b>India VIX {regime.upper()}" + (f" · {vix:.1f}" if vix else "") + f"</b> · {_now_hm()}\n"
        "Wider daily swings than usual, both ways.\n"
        "Market: high volatility — smaller size"
    )
    if dispatch(msg):
        _mark_fired(state, key, today)
        return 1
    return 0


def check_nifty_trend(state: dict, today: str) -> int:
    """Alert when Nifty 50 is in a confirmed downtrend (price < SMA20 < SMA50)."""
    try:
        from data.fetcher import fetch_single
        df = fetch_single("^NSEI", period="3mo")
    except Exception as e:
        print(f"[nifty] fetch failed: {e}")
        return 0
    if df is None or df.empty or len(df) < 50:
        return 0

    close = df["Close"]
    price = float(close.iloc[-1])
    sma20 = float(close.rolling(20).mean().iloc[-1])
    sma50 = float(close.rolling(50).mean().iloc[-1])
    if not (price < sma20 < sma50):
        return 0

    key = "nifty_downtrend"
    if _already_fired(state, key, today):
        return 0

    chg5 = (price / float(close.iloc[-6]) - 1) * 100 if len(close) >= 6 else 0.0
    msg = (
        f"📉 <b>Nifty 50 downtrend</b> · {_now_hm()}\n"
        f"Nifty {price:,.0f} ({chg5:+.1f}% 5d), below SMA20 ({sma20:,.0f}) and SMA50 ({sma50:,.0f}).\n"
        f"{_MARKET_DOWN}"
    )
    if dispatch(msg):
        _mark_fired(state, key, today)
        return 1
    return 0


# ─────────────────────────────────────────────────────────────────────────────
# Delivery digest — top positional picks from the pre-warmed snapshot
#
# Reads the ~745-ticker top-picks scan that scripts/warm_top_picks.py already
# writes every 15 min to trade_store KV, so this check does NOT rescan the
# universe. It only formats and sends. Fires ONCE per day, so the state key
# is date-only. Primary sender: warm-preopen-scan.yml, right after it writes
# a fresh snapshot. The 09:00 IST market-digest cron is a fallback only.
# ─────────────────────────────────────────────────────────────────────────────

_DIGEST_MAX_SNAPSHOT_AGE_H = 16

# The names the Morning Digest actually sent, so the 09:20 intraday watchlist
# reframes the same list instead of whatever the 15-min warmer wrote since.
_MORNING_PICKS_KEY = "morning_digest_picks"


def _snapshot_ist_label(gen_at, *, with_date: bool = False) -> str:
    """generated_at (UTC ISO) → 'HH:MM IST'; the raw stamp is UTC, not IST.
    with_date adds ', Thu 1 Oct' so a scan saved before a holiday or weekend
    isn't read as today's (the "this morning's …" follow-ups don't need it)."""
    from utils.snapshot_time import parse_snapshot_timestamp
    ts = parse_snapshot_timestamp(gen_at)
    if not ts:
        return "unknown time"
    ist = ts.astimezone(_IST)
    label = ist.strftime("%H:%M IST")
    # day without a leading zero; %-d is not portable to Windows
    return f"{label}, {ist:%a} {ist.day} {ist:%b}" if with_date else label


# Score line the record messages compare against ("70+ vs under 70"). It is a
# research cut for the calibration read only: since the 2026-11-25 audit (F2)
# alerts no longer relabel BUY as WATCH under it, so Telegram carries exactly
# the call the app shows (analysis/score.py action -> analysis/action_labels).
_WATCH_FLOOR = 70.0


def _digest_lines(buys: list, gen_at, max_picks: int, header: "str | None" = None) -> list:
    """Message lines for the Morning Delivery Digest (shared by the real
    digest and --mode=test-digest). One line per pick, action word first;
    the word is the one the app shows for the pick (no separate score floor)."""
    lines = [(header or "📈 <b>Morning Delivery Digest</b>")
             + f" · scan at {_snapshot_ist_label(gen_at, with_date=True)}"]

    shown = buys[:max_picks]
    for b in shown:
        price = b.get("price") or b.get("last_price") or b.get("current_price")
        price = price if isinstance(price, (int, float)) else None
        sec   = _h(str(b.get("sector", "") or "").strip()[:30])
        tk    = _base_symbol(b.get("ticker", "?"))
        v = _verdict_of(b)
        word = (verdict_display_label(v[0]) if v
                else action_display_label(str(b.get("action", "")).replace("_", " ")))
        under = _under_bar(b) if word in ("BUY", "STRONG BUY") else None
        word = "WATCH" if under else word
        stop, hold = _shown_stop(word, b, price)
        line = _stock_line(word, tk, price, stop, hold=hold)
        lines.append(line)
        plan = [_h(x) for x in _plan_bits(b, price)] if hold and _NO_STOP_NOTE not in line else []
        bar = f"under the buy bar: {_h(under)}" if under else ""
        score = f"score {b.get('score', 0)}/90" + (f" ({sec})" if sec else "")
        lines.append("   " + " · ".join(x for x in (score, bar, *plan) if x))

    # BUY / STRONG BUY verdicts further down the scan than the top max_picks
    extra = []
    for b in buys[max_picks:]:
        v = _verdict_of(b)
        if v and v[0] in _VERDICT_ALERT_TIERS and _has_stop(_pick_stop(b)) and not _under_bar(b):
            extra.append((v, b))
    if extra:
        extra.sort(key=lambda e: (e[0][0] != "STRONG BUY", -float(e[1].get("score") or 0)))
        names, used = [], 0
        for (verdict, _conv), b in extra:
            item = f"<b>{_h(_base_symbol(b.get('ticker', '?')))}</b>" + (" ★" if verdict == "STRONG BUY" else "")
            if used + len(_plain(item)) > 70:
                names.append(f"+{len(extra) - len(names)} more")
                break
            names.append(item)
            used += len(_plain(item)) + 3
        lines.append("Also BUY further down (★ strong): " + " · ".join(names))
    lines.append(_FOOTER)
    return _with_hold_line(lines)


def check_delivery_digest(state: dict, today: str, *, max_picks: int = 5) -> int:
    """Read persisted Top Picks snapshot and email/Telegram the top delivery
    candidates for the day. One fire per day (state-deduplicated)."""
    key = "delivery_digest"
    if _already_fired(state, key, today):
        return 0

    try:
        import trade_store as store
    except Exception as _e:
        print(f"[digest] trade_store import failed: {_e}")
        return 0

    try:
        snap = _snapshot_kv(store, "top_picks_snapshot")
    except Exception as _e:
        print(f"[digest] kv_get failed: {_e}")
        return 0

    if not (snap and isinstance(snap, dict) and isinstance(snap.get("data"), dict)):
        print("[digest] no persisted top-picks snapshot yet — skipping")
        return 0

    gen_at = snap.get("generated_at", "unknown")
    # Don't present an old scan as "today's". snapshot_age_seconds() is
    # timezone-safe (warmer stamps aware UTC; legacy naive stamps read as UTC).
    # 16h still accepts last evening's post-close scan (same closing prices a
    # pre-open scan would see) but rejects Friday's snapshot on Monday. Not
    # marked fired, so a later run with a fresh snapshot can still send.
    from utils.snapshot_time import snapshot_age_seconds
    _age_s = snapshot_age_seconds(gen_at)
    _age_h = None if _age_s is None else _age_s / 3600
    if _age_h is None or _age_h > _DIGEST_MAX_SNAPSHOT_AGE_H:
        print(f"[digest] snapshot is stale (generated_at={gen_at}) — skipping")
        return 0

    buys = snap["data"].get("buys") or []
    if not buys:
        print("[digest] snapshot has 0 buys — nothing to send")
        return 0

    msg = "\n".join(_digest_lines(buys, gen_at, max_picks))

    if dispatch(msg, subject="Morning Delivery Digest — NSE Smart Investor"):
        _mark_fired(state, key, today)
        try:
            store.kv_set(_MORNING_PICKS_KEY,
                         {"date": today, "generated_at": gen_at, "buys": buys[:max_picks]},
                         user_id="_system")
        except Exception as _e:
            print(f"[digest] could not save today's picks for the intraday watchlist: {_e}")
        return 1
    return 0


# ─────────────────────────────────────────────────────────────────────────────
# Momentum opportunities — pure scanner + fetcher, fires every 30 min
# ─────────────────────────────────────────────────────────────────────────────

def check_momentum_opportunities(state: dict, today: str, *, top_n: int = 8) -> int:
    """Run the Donchian-55 momentum scan over the niftytotalmarket universe
    and send a digest. Deduped by (today + hour bucket) so we get at most 2
    fires per day from the every-30-min workflow trigger — one mid-morning
    push and one afternoon push, not the same list every 30 min.

    The 30-min cadence is intentional: momentum breakouts hold for hours,
    not minutes, and a 15-min ping would spam identical lists.
    """
    now_ist = datetime.datetime.now(_IST)
    # Bucket: "am" (before 12:30) vs "pm" — one digest per bucket per day
    bucket = "am" if now_ist.hour < 12 or (now_ist.hour == 12 and now_ist.minute < 30) else "pm"
    key = f"momentum_{bucket}"
    if _already_fired(state, key, today):
        return 0

    try:
        from analysis.momentum_scanner import (
            scan_momentum, format_momentum_message, MomentumConfig,
        )
        from data.fetcher import fetch_single
        from data.universe import get_universe
    except Exception as _e:
        print(f"[momentum] import failed: {_e}")
        return 0

    try:
        universe = get_universe("niftytotalmarket")
    except Exception as _e:
        print(f"[momentum] universe load failed: {_e}")
        return 0

    def _fetch(ticker: str):
        try:
            df = fetch_single(ticker, period="2y")
            return df
        except Exception as _fe:
            _log.debug("momentum fetch failed for %s: %s", ticker, _fe)
            return None

    try:
        nifty_df = fetch_single("^NSEI", period="2y")
    except Exception as _e:
        print(f"[momentum] nifty fetch failed (RS will fall back to absolute): {_e}")
        nifty_df = None

    cfg = MomentumConfig(top_n=top_n)
    print(f"[momentum] scanning {len(universe)} tickers ({bucket} bucket)...")
    candidates = scan_momentum(universe, _fetch, nifty_history=nifty_df, cfg=cfg)

    msg = format_momentum_message(candidates)
    subject = (
        f"Momentum Scan — {len(candidates)} setup(s) surfaced"
        if candidates else "Momentum Scan — quiet day"
    )
    if dispatch(msg, subject=subject):
        _mark_fired(state, key, today)
        return 1
    return 0


# ─────────────────────────────────────────────────────────────────────────────
# Diagnostic mode — proves end-to-end delivery
#
# check_test_alert unconditionally sends a "hello" message through EVERY
# configured channel, with per-channel success reporting printed to the
# workflow log. Use this to debug "I ran the workflow but nothing arrived":
# it will tell you exactly which channel is broken (or that both worked
# and the mail landed in Promotions / All Mail / a filter).
# ─────────────────────────────────────────────────────────────────────────────

def check_test_verdict_alert(state: dict, today: str) -> int:
    """Send ONE sample verdict alert, formatted by the real formatter, for a
    made-up ticker and clearly marked TEST. No dedup, no market data read."""
    class _FV:
        conviction = 88
    sample = {"ticker": "SAMPLE.NS", "score": 70.0, "price": 1234.50, "sl": 1180.00,
              "tp": 1340.00, "sector": "Pharma", "horizon": "Positional (2–4 weeks)"}
    now_utc = datetime.datetime.now(datetime.timezone.utc).isoformat()
    lines = [f"🧪 <b>TEST — sample STRONG BUY alert (not a real stock)</b> · {_now_hm()}"]
    lines += _format_verdict_alert("STRONG BUY", sample, _FV(), _MARKET_DOWN, now_utc)
    return 1 if dispatch("\n".join(lines), subject="NSE Smart Investor — sample BUY alert") else 0


def check_test_digest(state: dict, today: str, *, max_picks: int = 5) -> int:
    """Send the Morning Digest built from the latest saved scan, even if stale,
    under a TEST header. No dedup, no staleness gate, and it does NOT save
    today's picks, so the real digest and intraday checks are unaffected."""
    try:
        import trade_store as store
        snap = _snapshot_kv(store, "top_picks_snapshot")
    except Exception as _e:
        print(f"[test-digest] snapshot read failed: {_e}")
        return 0
    if not (snap and isinstance(snap, dict) and isinstance(snap.get("data"), dict)):
        print("[test-digest] no persisted top-picks snapshot")
        return 0
    gen_at = snap.get("generated_at", "unknown")
    buys = snap["data"].get("buys") or []
    if not buys:
        print("[test-digest] snapshot has 0 picks")
        return 0
    header = "🧪 <b>TEST — Morning Digest (last saved scan, may be stale)</b>"
    msg = "\n".join(_digest_lines(buys, gen_at, max_picks, header=header))
    return 1 if dispatch(msg, subject="NSE Smart Investor — TEST morning digest") else 0


def check_test_alert(state: dict, today: str) -> int:
    """Fire a one-shot diagnostic message via Telegram AND Gmail with per-
    channel success reporting. No dedup — every invocation attempts a send
    so you can retry until it works. Returns 1 if any channel succeeded.
    """
    now_ist = datetime.datetime.now(_IST).strftime("%Y-%m-%d %H:%M:%S")
    body_html = (
        f"🧪 <b>NSE Smart Investor — Test Alert</b> · {now_ist[11:16]}\n"
        "The send path works. Real alerts arrive on this same channel.\n"
        "No market data attached."
    )
    subject = f"NSE Smart Investor test alert — {now_ist} IST"

    # Report per-channel status BEFORE dispatch so the log tells the whole story
    _tg_env    = bool(os.environ.get("TELEGRAM_BOT_TOKEN") and os.environ.get("TELEGRAM_CHAT_ID"))
    _gmail_env = bool(
        os.environ.get("ALERT_GMAIL_ADDRESS")
        and os.environ.get("ALERT_GMAIL_APP_PASSWORD")
        and os.environ.get("ALERT_GMAIL_TO")
    )
    print(f"[test] TELEGRAM secrets present: {_tg_env}")
    print(f"[test]    ALERT_GMAIL_ADDRESS      set: {bool(os.environ.get('ALERT_GMAIL_ADDRESS'))}")
    print(f"[test]    ALERT_GMAIL_APP_PASSWORD set: {bool(os.environ.get('ALERT_GMAIL_APP_PASSWORD'))}")
    print(f"[test]    ALERT_GMAIL_TO           set: {bool(os.environ.get('ALERT_GMAIL_TO'))}")
    print(f"[test]    TELEGRAM_BOT_TOKEN       set: {bool(os.environ.get('TELEGRAM_BOT_TOKEN'))}")
    print(f"[test]    TELEGRAM_CHAT_ID         set: {bool(os.environ.get('TELEGRAM_CHAT_ID'))}")

    _tg_ok    = send_telegram(body_html)
    _gmail_ok = send_gmail(subject, body_html)

    print(f"[test] Telegram send returned: {_tg_ok}")
    if len(bots(model=True)) > 1:   # second bot configured: prove it too
        send_telegram("🧪 <b>Test — Model report bot</b>\nScorecards and job health arrive here. If you "
                      "see this in the Market &amp; calls chat instead, the new token or chat id is wrong, "
                      "or you have not pressed Start in the new bot.", model=True)
    print(f"[test] Gmail    send returned: {_gmail_ok}")

    if _tg_ok or _gmail_ok:
        print("[test] SUCCESS — at least one channel accepted the message. "
              "If you don't see it in Telegram/Gmail, check: (1) Gmail Spam / "
              "Promotions / All Mail folders, (2) that you sent your bot the "
              "initial 'hi' message so it can DM you, (3) the recipient "
              "address in ALERT_GMAIL_TO.")
        return 1

    print("[test] FAILURE — no channel accepted the message. "
          "Check the *_ok logs above: if send_telegram printed 'FAILED' the "
          "bot token or chat id is wrong; if send_gmail's GmailAlerter said "
          "console-fallback, one or more ALERT_GMAIL_* secrets are missing "
          "or misspelled.")
    return 0


# ─────────────────────────────────────────────────────────────────────────────
# Portfolio posture — analyse Angel One holdings + intraday positions
#
# Fires once per day (typically 14:00 IST via the market-digest workflow's
# 3rd cron) and sends a message listing only the holdings that need
# attention: EXIT_WATCH, TRIM_WATCH, ADD_WATCH, plus intraday STOP_HIT /
# TARGET_HIT / TRAIL_TIGHTER. If everything is HOLD/RUNNING, no message
# (only_actionable=True by default in format_portfolio_message).
# ─────────────────────────────────────────────────────────────────────────────

def _manual_holdings_for_posture() -> list:
    """My Portfolio holdings (KV manual_portfolio_holdings) in the shape
    analysis.portfolio_posture expects: symbol / qty / avg_price."""
    try:
        from utils.portfolios import all_rows
        rows = all_rows()
    except Exception as e:
        print(f"[portfolio] My Portfolio read failed: {e}")
        return []
    out = []
    for h in rows if isinstance(rows, list) else []:
        sym = str(h.get("ticker", "")).upper().replace(".NS", "").replace(".BO", "").strip()
        try:
            qty = int(float(h.get("quantity") or h.get("qty") or 0))
            avg = float(h.get("avg_buy_price") or h.get("avg_price") or 0)
        except (TypeError, ValueError):
            continue
        if sym and qty > 0:
            out.append({"symbol": sym, "qty": qty, "avg_price": avg})
    return out


def _short_skip_reason(reason: str) -> str:
    r = str(reason)
    if "could not be fetched" in r:
        return "price history unavailable"
    if "trading days" in r:
        return "too little history"
    return r[:40]


def _not_analysed_line(skipped: list) -> str:
    """'Not analysed: VEDL, PFC (price history unavailable)' — one line, grouped by reason."""
    groups: dict = {}
    for sk in skipped:
        groups.setdefault(_short_skip_reason(sk.get("reason", "")), []).append(_h(sk.get("symbol", "?")))
    return "Not analysed: " + " · ".join(f"{', '.join(v)} ({k})" for k, v in groups.items())


def _log_portfolio_advice(hpost: list, today: str) -> None:
    """Save today's new add / trim / sell advice for grading on Verdict Calibration."""
    try:
        import trade_store as store
        from analysis.portfolio_posture import ADVICE_LOG_KEY, record_advice
        log = store.kv_get(ADVICE_LOG_KEY, None, user_id="_system")
        store.kv_set(ADVICE_LOG_KEY, record_advice(log, hpost, today), user_id="_system")
    except Exception as e:                                  # noqa: BLE001 — never block the alert
        print(f"[portfolio] could not log advice: {type(e).__name__}: {e}")


def check_portfolio_posture(state: dict, today: str, *, test: bool = False,
                            always: bool = False) -> int:
    """Fetch Angel One holdings + positions, run posture analysis, alert only
    on actionable rows. Requires ANGEL_* env vars — silently no-ops otherwise
    (Angel One is optional; we can't analyse a portfolio we can't see).

    test=True (--mode=test-posture): every row incl. HOLD, under a TEST
    header, no dedup read or write."""
    key = "portfolio_posture"
    if not test and _already_fired(state, key, today):
        return 0

    try:
        from analysis.portfolio_posture import (
            NO_FLAGGED_POSTURES, analyse_holdings, analyse_positions,
            format_portfolio_message,
        )
        from data.angel_fetcher import get_holdings, get_positions
        from data.fetcher import fetch_single
    except Exception as _e:
        print(f"[portfolio] import failed: {_e}")
        return 0

    # Holdings come from the My Portfolio page (owner's choice, 9 Nov); Angel
    # One is only the fallback when that list is empty. Intraday positions
    # exist only at the broker, so they still come from Angel when configured.
    holdings = _manual_holdings_for_posture()
    if holdings:
        print(f"[portfolio] using {len(holdings)} My Portfolio holding(s)")
    else:
        try:
            holdings = get_holdings() or []
        except Exception as _e:
            print(f"[portfolio] get_holdings failed (Angel One session issue?): {_e}")
            holdings = []
    try:
        positions = (get_positions() or {}).get("day", []) or []
    except Exception as _e:
        print(f"[portfolio] get_positions failed: {_e}")
        positions = []

    if not holdings and not positions:
        print("[portfolio] no holdings / positions — nothing to analyse")
        return 0

    def _fetch(sym):
        # Holdings carry bare NSE symbols (RELIANCE); the price tiers want RELIANCE.NS.
        s = str(sym).upper()
        if not s.endswith((".NS", ".BO")) and not s.startswith("^"):
            s += ".NS"
        try:
            return fetch_single(s, period="2y")
        except Exception:
            return None

    try:
        nifty_df = fetch_single("^NSEI", period="2y")
    except Exception:
        nifty_df = None

    print(f"[portfolio] analysing {len(holdings)} holdings + {len(positions)} intraday positions")
    skipped: list = []
    hpost = analyse_holdings(holdings, _fetch, nifty_history=nifty_df, skipped=skipped)
    ipost = analyse_positions(positions, _fetch)
    for sk in skipped:
        print(f"[portfolio] could not analyse {sk['symbol']}: {sk['reason']}")
    if not test:
        _log_portfolio_advice(hpost, today)

    msg = format_portfolio_message(hpost, ipost, only_actionable=not test)
    # FIX POSTURE-SKIP (2026-10-03): holdings that produced no posture used to
    # vanish, so "couldn't analyse anything" read as "all HOLD". Say so instead.
    if skipped:
        skip_block = "\n" + _not_analysed_line(skipped)
        if NO_FLAGGED_POSTURES in msg and not hpost and not ipost:
            msg = (f"📋 <b>Portfolio Posture</b> · {_now_hm()}\n"
                   "No holding could be analysed." + skip_block)
        else:
            msg += skip_block
    if test:
        msg = "🧪 <b>TEST — Portfolio Posture (all rows, incl. HOLD)</b>\n" + msg
        return 1 if dispatch(msg, subject="NSE Smart Investor — TEST portfolio posture") else 0
    # Suppress the 'nothing to do' message from the daily digest — the whole
    # point of an alert is to surface something. If everything is HOLD,
    # count it as fired-successfully (dedup key set) so we don't keep polling.
    if NO_FLAGGED_POSTURES in msg and not skipped:
        if always:
            # After-close run (--always): the owner wants a daily portfolio
            # line even when nothing needs attention.
            steady = (f"📋 <b>Portfolio after the close</b> · {_now_hm()}\n"
                      f"HOLD all {len(hpost)} holding(s) — nothing needs attention today.")
            if dispatch(steady, subject="Portfolio after the close — all steady"):
                _mark_fired(state, key, today)
                return 1
            return 0
        _mark_fired(state, key, today)
        print("[portfolio] all HOLD/RUNNING — no message sent")
        return 0
    if not hpost and not ipost and skipped:
        # Nothing analysable: report it once a day rather than staying silent.
        if dispatch(msg, subject="Portfolio Posture — holdings could not be analysed"):
            _mark_fired(state, key, today)
            return 1
        return 0

    if dispatch(msg, subject=f"Portfolio Posture — {len(hpost)+len(ipost)} row(s) need attention"):
        _mark_fired(state, key, today)
        return 1
    return 0


# ─────────────────────────────────────────────────────────────────────────────
# Intraday morning watchlist — 09:20 IST
#
# The Morning Digest names with reference levels in plain words (no ORB /
# ATR / stop / target jargon — the user asked for clearer intraday language,
# 2026-10-02): yesterday's close ± half a typical day's move (ATR-14), and a
# next level 1.5 typical moves above the upside one. The levels are saved
# (KV intraday_levels) for the opening update and the ±2% move alerts.
# ─────────────────────────────────────────────────────────────────────────────

def check_intraday_watchlist(state: dict, today: str, *, max_picks: int = 5) -> int:
    """Reference levels for today's picks, in plain language. Once per day."""
    key = "intraday_watchlist"
    if _already_fired(state, key, today):
        return 0

    try:
        import trade_store as store
        from analysis.intraday_levels import daily_levels
        from data.fetcher import fetch_single
    except Exception as _e:
        print(f"[intraday] import failed: {_e}")
        return 0

    # Prefer the exact list this morning's digest sent; fall back to the
    # latest snapshot (and say so) if the digest didn't go out today.
    morning = _today_picks(store, today)
    if morning:
        buys = morning["buys"]
        source = (f"this morning's Delivery Digest "
                  f"(scan at {_snapshot_ist_label(morning.get('generated_at'))})")
    else:
        try:
            snap = _snapshot_kv(store, "top_picks_snapshot")
        except Exception as _e:
            print(f"[intraday] kv_get failed: {_e}")
            return 0

        if not (snap and isinstance(snap, dict) and isinstance(snap.get("data"), dict)):
            print("[intraday] no persisted top-picks snapshot — skipping")
            return 0

        buys = snap["data"].get("buys") or []
        source = f"the latest delivery scan (at {_snapshot_ist_label(snap.get('generated_at'))})"
    if not buys:
        print("[intraday] snapshot has 0 buys — nothing to reformat")
        return 0

    lines = [f"⚡ <b>Intraday Watchlist</b> · {_now_hm()}", f"From {source}"]
    saved: dict[str, dict] = {}
    for b in buys[:max_picks]:
        tk = b.get("ticker", "?")
        base = _base_symbol(tk)
        try:
            df = fetch_single(tk, period="3mo")
        except Exception as _fe:
            _log.debug("intraday fetch failed for %s: %s", tk, _fe)
            df = None
        lv = daily_levels(df)
        if lv is None:
            # Skip the levels for this row but still surface the name
            lines.append(f"<b>{_h(base)}</b> — not enough price history for levels")
            continue
        saved[base] = lv
        pct = lv["atr"] / lv["y_close"] * 100
        lines.append(f"<b>{_h(base)}</b> closed ₹{lv['y_close']:,.2f} yesterday · "
                     f"typical day's move ₹{lv['atr']:,.2f} ({pct:.1f}%)")
        lines.append(f"   ▲ Upside level ₹{lv['up']:,.2f} · next level above it ₹{lv['next_up']:,.2f}"
                     f" · ▼ Downside level ₹{lv['down']:,.2f}")

    lines.append("<i>Above ▲ = past its normal range up; below ▼ = past it down.</i>")

    if not saved:
        print("[intraday] no rows could be enriched — skipping send")
        return 0

    msg = "\n".join(lines)
    if dispatch(msg, subject="Intraday Watchlist — NSE Smart Investor"):
        _mark_fired(state, key, today)
        try:
            store.kv_set(_LEVELS_KEY, {"date": today, "levels": saved}, user_id="_system")
        except Exception as _e:
            print(f"[intraday] could not save today's levels: {_e}")
        return 1
    return 0


# ─────────────────────────────────────────────────────────────────────────────
# Sunday weekly digest — 09:00 IST Sunday
#
# Zooms out from the daily fires: current top-picks list, journal entries
# added this week, and any reviews due next week. Meant for the "how did
# my thesis basket evolve" question rather than "what's fresh today".
# ─────────────────────────────────────────────────────────────────────────────

def check_tomorrow_watchlist(state: dict, today: str, *, top_n: int = 5) -> int:
    """After-close message from the Tomorrow's Watchlist snapshot the 15:50
    warm-up just wrote: top breakout names for the next session.
    Once per day. Descriptive, not advice."""
    key = "tomorrow_watchlist"
    if _already_fired(state, key, today):
        return 0
    try:
        from utils.nse_holidays import is_trading_day
        if not is_trading_day(datetime.date.fromisoformat(today)):
            # The 15:50 warm-up still runs on a holiday and re-scans the last
            # session, so sending would repeat yesterday's list as "tomorrow".
            print(f"[tomorrow] {today} is not an NSE trading day — skipping")
            return 0
    except Exception as e:
        print(f"[tomorrow] holiday check failed ({e}) — sending anyway")
    try:
        import trade_store as store
        from utils.snapshot_time import snapshot_age_seconds
        snap = store.kv_get("tomorrow_watchlist_snapshot", user_id="_system")
    except Exception as e:
        print(f"[tomorrow] snapshot read failed: {e}")
        return 0
    if not (snap and isinstance(snap, dict) and isinstance(snap.get("data"), dict)):
        print("[tomorrow] no Tomorrow's Watchlist snapshot")
        return _tomorrow_unavailable(state, today, None)
    gen_at = snap.get("generated_at", "unknown")
    _age = snapshot_age_seconds(gen_at)
    if _age is None or _age / 3600 > _TOMORROW_MAX_SNAPSHOT_AGE_H:
        print(f"[tomorrow] snapshot is stale (generated_at={gen_at}) — skipping")
        return _tomorrow_unavailable(state, today, gen_at)
    lines = tomorrow_watchlist_lines(snap["data"], gen_at, top_n=top_n)
    if not lines:
        print("[tomorrow] breakout list is empty — nothing to send")
        return 0
    if dispatch("\n".join(lines), subject="Tomorrow's Watchlist — NSE Smart Investor"):
        _mark_fired(state, key, today)
        return 1
    return 0


def _tomorrow_unavailable(state: dict, today: str, gen_at) -> int:
    """One short note a day when today's watchlist could not be built (25-27 Nov the
    warm-up timed out and the old snapshot was skipped without a word). Its own dedupe
    key, so a later run that does build the list still sends it."""
    key = "tomorrow_watchlist_missing"
    if _already_fired(state, key, today):
        return 0
    from utils.snapshot_time import ist_label
    last = ist_label(gen_at, "%a %d %b %H:%M IST") if gen_at else ""
    msg = (f"🌙 <b>Tomorrow's Watchlist</b> · {_day_label(today)}\n"
           "Today's list could not be built: the after-close scan did not finish. "
           + (f"The app still shows the last list ({_h(last)}), which is not for tomorrow."
              if last else "There is no earlier list to show."))
    if dispatch(msg, subject="Tomorrow's Watchlist not built — NSE Smart Investor"):
        _mark_fired(state, key, today)
        return 1
    return 0


def _tomorrow_row(p: dict, word: str) -> str:
    """'BUY  <b>B1</b>  above ₹100.00 · stop ₹94.00 · score 70/90'. A BUY with
    no stop reads WATCH with a 'no stop available' note (audit F5)."""
    sym = _base_symbol(p.get("ticker"))
    ref = p.get("entry")
    stop = p.get("sl")
    under = _under_bar(p) if word == "BUY" else None
    if under:   # a breakout under the high bar is a watch: no stop line (owner, 17 Dec 2026)
        word, stop = "WATCH", None
        lead = f"under the buy bar: {_h(under)}"
    elif word == "BUY":
        lead = f"above {_rs(ref)}" if ref else ""
        stop = _pick_stop(p, ref)
        if not _has_stop(stop):
            _log.warning("tomorrow-watchlist BUY %s has no stop: sent as WATCH", sym)
            word, lead = "WATCH", ", ".join(x for x in (lead, _NO_STOP_NOTE) if x)
    elif word == "SELL":
        lead = f"below {_rs(ref)}" if ref else ""
    else:
        lead = "— bounce setup"
    tail = [x for x in (f"stop {_rs(stop)}" + (" (15% below)" if word == "BUY" else "") if stop else "",
                        f"score {p.get('score')}/90") if x]
    return f"{word}  <b>{_h(sym)}</b>  " + " · ".join([lead] + tail if lead else tail)


def tomorrow_watchlist_lines(data: dict, gen_at, *, top_n: int = 5) -> list:
    """Message body for check_tomorrow_watchlist; [] when there is nothing to show.
    Breakout -> BUY above ref. Reversals are not sent (owner, 22 Dec 2026: bullish reversals lost to
    the average stock and are hidden; bearish ones are warnings, not "bounce setups")."""
    sections = [("🚀 <b>Breakouts</b>", "BUY", data.get("breakout_candidates") or [])]
    if not any(items for _, _, items in sections) and not data.get("bear_scoring_active"):
        return []
    lines = [f"🌙 <b>Tomorrow's Watchlist</b> · scan at {_snapshot_ist_label(gen_at, with_date=True)}"]
    for title, word, items in sections:
        if not items:
            if word == "BUY" and data.get("bear_scoring_active"):
                rg = str(data.get("regime_label") or "bear").replace("_", " ")
                lines.append(f"{title}: none — held back in the {_h(rg)} market until the trend turns")
            continue
        lines.append(title)
        lines += [_tomorrow_row(p, word) for p in items[:top_n]]
    lines.append(_FOOTER)
    return _with_hold_line(lines)


def check_weekly_scorecard(state: dict, today: str, now: datetime.datetime | None = None) -> int:
    """Friday after the close: how this week's Top Picks and Tomorrow's
    Watchlist names moved since they were logged, against the Nifty over the
    same span, one section per list (watchlist down-setups judged as
    down-calls). Once per ISO week. Descriptive only — a record of past calls,
    not advice."""
    now = (now or datetime.datetime.now(_IST)).astimezone(_IST)
    if now.weekday() != 4:
        print(f"[scorecard] not Friday (weekday={now.weekday()}) — skipping")
        return 0
    key = f"weekly_scorecard_{now:%G-W%V}"
    if _already_fired(state, key, today):
        return 0
    try:
        from analysis import verdict_ledger as vl
        from data.fetcher import fetch_single
        ledger = vl.load_ledger(limit=1_000_000)
    except Exception as e:
        print(f"[scorecard] ledger read failed: {e}")
        return 0
    if vl.ledger_error(ledger) or ledger.empty:
        print("[scorecard] ledger empty or unreadable — nothing to send")
        return 0
    monday = (now - datetime.timedelta(days=now.weekday())).date().isoformat()
    week = ledger[(ledger["logged_date"].astype(str) >= monday)
                  & (ledger["logged_date"].astype(str) <= today)
                  & ledger["source"].isin(("shadow_auto", "tomorrow_watchlist"))]
    if week.empty:
        print("[scorecard] no Top Picks or Tomorrow's Watchlist names logged this week")
        return 0
    week = vl.with_list_buckets(week)
    prices = {}
    for tk in week["ticker"].unique():
        q = _quote(_base_symbol(tk))
        if q and q.get("price"):
            prices[tk] = float(q["price"])
    nifty_close, nifty_now = None, None
    try:
        nifty = fetch_single("^NSEI", period="1mo")
        nifty_close = nifty["Close"]
        nifty_now = float(nifty_close.dropna().iloc[-1])
    except Exception as e:
        print(f"[scorecard] Nifty history unavailable: {e}")
    sector_of = None
    try:
        from data.universe import get_sector as sector_of
    except Exception as e:
        print(f"[scorecard] sector map unavailable: {e}")
    cards = vl.week_scorecard_by_list(week, prices, nifty_close, nifty_now, sector_of=sector_of)
    if not cards:
        print("[scorecard] no prices for this week's names — nothing to send")
        return 0
    lines = weekly_scorecard_lines(cards, monday, today)
    try:    # the week's results / news BUY calls, graded; goes above the closing line
        from alerts.catalyst_alerts import week_record, week_record_lines
        extra = week_record_lines(week_record(monday, today), _h)
        if extra:
            lines[-1:-1] = [*extra, ""]
    except Exception as e:
        print(f"[scorecard] catalyst record skipped: {e}")
    if dispatch("\n".join(lines), subject="Weekly report card — NSE Smart Investor", model=True):
        _mark_fired(state, key, today)
        try:    # the longer record, as its own short message so the card stays within its line cap
            from analysis.calibration_summary import record_summary
            more = longer_record_lines(record_summary(ledger))
            if more:
                dispatch("\n".join(more), subject="Longer record — NSE Smart Investor", model=True)
        except Exception as e:
            print(f"[scorecard] longer record skipped: {e}")
        return 1
    return 0


def _day_label(iso: str) -> str:
    """'2026-11-02' -> 'Mon 2 Nov' (the form the other cards use); the input
    comes back unchanged when it is not an ISO date."""
    try:
        d = datetime.date.fromisoformat(str(iso)[:10])
    except ValueError:
        return str(iso)
    return f"{d:%a} {d.day} {d:%b}"


def _record_part(r: "dict | None") -> str:
    return (f"{r['avg_alpha']:+.1f} pts vs the Nifty · ahead on {r['day_win_pct']:.0f}% of "
            f"{r['days']} days") if r and r.get("day_win_pct") is not None else ""


def longer_record_lines(rec: dict) -> list:
    """Friday's short 'longer record' message from
    analysis.calibration_summary.record_summary: every BUY / STRONG BUY call
    since logging began, 5 and 20 sessions on, plus score 70+ against under 70.
    [] when nothing has settled. Past calls only; changes no rule."""
    rows = []
    for h in (5, 20):
        part = _record_part(rec.get(f"bullish_{h}"))
        if part:
            rows.append(f"{h} sessions on: {part} ({rec[f'bullish_{h}']['picks']} calls)")
    hi, lo = rec.get("at_floor_20"), rec.get("under_floor_20")
    if hi and lo:
        rows.append(f"Score {_WATCH_FLOOR:.0f}+ after 20 sessions: {hi['avg_alpha']:+.1f} pts · "
                    f"under {_WATCH_FLOOR:.0f}: {lo['avg_alpha']:+.1f} pts")
    if not rows:
        return []
    since = _day_label(rec["since"]) if rec.get("since") else "the start"
    return [f"📏 <b>Longer record</b> · every BUY call since {since}", *rows,
            "<i>Ahead on well over half the days, over many more days, would be an edge. "
            "Past calls, not a guarantee.</i>"]


def _names_line(rows: list) -> str:
    return " · ".join(f"{_h(_base_symbol(r['ticker']))} {r['move']:+.1f}%" for r in rows)


def _n_names(n: int) -> str:
    return f"{n} name{'' if n == 1 else 's'}"


def _sector_lines(sectors: list) -> list:
    """'By sector' rows for the report card: the sectors whose names ran furthest
    ahead of the Nifty and those furthest behind (week_scorecard `sectors`,
    already ordered best first). Empty when fewer than two sectors qualify."""
    if len(sectors) < 2:
        return []

    def _fmt(rows: list) -> str:
        return " · ".join(f"{_h(r['sector'])} {r['mean_edge']:+.1f} pts ({r['n']})" for r in rows)

    top = sectors[:3]
    bottom = [r for r in sectors[::-1][:3] if r not in top]
    out = [f"By sector, vs the Nifty (names): {_fmt(top)}"]
    if bottom:
        out.append(f"Furthest behind: {_fmt(bottom)}")
    return out


def weekly_scorecard_lines(cards: dict, monday: str, today: str) -> list:
    """Message body for check_weekly_scorecard: a Top Picks section and a
    Tomorrow's Watchlist section (up-setups and down-setups kept apart)."""
    lines = [f"🧾 <b>Weekly report card</b> · {_day_label(monday)} → {_day_label(today)}",
             "Each name from its first logged price this week, vs the Nifty over the same days."]
    tp = cards.get("top_picks")
    if tp:
        lines += [f"⭐ <b>Top Picks</b> · {_n_names(tp['n'])}",
                  f"Average move <b>{tp['mean_move']:+.1f}%</b> · {tp['up']} up / "
                  f"{tp['n'] - tp['up']} down or flat"]
        if tp.get("mean_edge") is not None:
            lines.append(f"Vs the Nifty: <b>{tp['mean_edge']:+.1f} pts</b> · "
                         f"{tp['hits']} of {tp['n_edge']} ahead")
        if tp.get("median_move") is not None and tp["n"] >= 5:
            lines.append(f"Middle name (median): {tp['median_move']:+.1f}% — a few big moves can carry the average")
        if tp["best"]:
            lines.append(f"{'Most up' if tp['worst'] else 'Moves'}: {_names_line(tp['best'])}")
        if tp["worst"]:
            lines.append(f"Most down: {_names_line(tp['worst'])}")
        lines += _sector_lines(tp.get("sectors") or [])
    up, down = cards.get("watchlist_up"), cards.get("watchlist_down")
    if up or down:
        lines += ["🌙 <b>Tomorrow's Watchlist</b>"]
        for card, title, hit_word in ((up, "📈 BUY setups (breakout, bullish reversal)", "ahead of"),
                                      (down, "📉 SELL setups (breakdown, bearish reversal)", "lagged")):
            if not card:
                continue
            row = f"{title} · {_n_names(card['n'])} · avg {card['mean_move']:+.1f}%"
            if card.get("mean_edge") is not None:
                row += f" · {card['hits']} of {card['n_edge']} {hit_word} the Nifty ({card['mean_edge']:+.1f} pts)"
            lines += [row, f"   Moved most as flagged: {_names_line(card['best'])}"]
    lines += ["<i>One week is noise — the Verdict Calibration page keeps the longer record.</i>"]
    return lines


def check_weekly_digest(state: dict, today: str) -> int:
    """Sunday-only weekly summary. Once per week."""
    # Dedup by ISO week — one fire per week, not per day
    _week_id = datetime.datetime.strptime(today, "%Y-%m-%d").strftime("%G-W%V")
    key = f"weekly_digest_{_week_id}"
    if _already_fired(state, key, today):
        return 0

    now_ist = datetime.datetime.now(_IST)
    # Sunday guard — check_alerts.py's dispatcher gates the fire time but
    # the mode itself belt-and-braces refuses to run mid-week even if
    # someone workflow_dispatch's it (weekly ≠ daily).
    if now_ist.weekday() != 6:   # Monday=0 ... Sunday=6
        print(f"[weekly] not Sunday (weekday={now_ist.weekday()}) — skipping")
        return 0

    lines = [f"📆 <b>Weekly Digest — week ahead</b> · {_day_label(today)}"]

    # Section 1 — current top-picks list (from the persisted snapshot)
    try:
        import trade_store as store
        snap = _snapshot_kv(store, "top_picks_snapshot")
        buys = (snap or {}).get("data", {}).get("buys", []) or []
    except Exception as _e:
        print(f"[weekly] snapshot read failed: {_e}")
        buys = []

    if buys:
        lines.append("<b>Top scores from the delivery scan</b>")
        for b in buys[:5]:
            act = _bar_word(action_display_label(str(b.get("action", "")).replace("_", " ")), b)
            price = b.get("price") or b.get("last_price")
            _px = price if isinstance(price, (int, float)) else None
            _stop, _hold = _shown_stop(act, b, _px)
            lines.append(_stock_line(act, _base_symbol(b.get("ticker", "?")), _px, _stop,
                                     extra=f"score {b.get('score', 0)}/90", hold=_hold))
    else:
        lines.append("No top-picks snapshot this week.")

    # Section 2 — journal entries added this week
    try:
        from alerts.journal_store import read_entries
        entries = read_entries()
    except Exception as _e:
        print(f"[weekly] journal read failed: {_e}")
        entries = []

    _week_start = (now_ist - datetime.timedelta(days=7)).date().isoformat()
    recent = [e for e in entries if e.added_date >= _week_start]
    if recent:
        lines.append(f"<b>Journal entries this week — {len(recent)}</b>")
        for e in recent[:5]:
            lines.append(f"• <b>{_h(e.ticker)}</b> ({_h(e.status)}) — {_h(e.thesis[:60])}")

    # Section 3 — reviews due in the next 7 days
    _due_cutoff = (now_ist + datetime.timedelta(days=7)).date().isoformat()
    due = [
        e for e in entries
        if e.status == "open" and e.review_date and e.review_date <= _due_cutoff
    ]
    if due:
        lines.append(f"<b>Journal reviews due next week — {len(due)}</b>")
        for e in sorted(due, key=lambda x: x.review_date)[:5]:
            lines.append(f"• <b>{_h(e.ticker)}</b> — review by {e.review_date}: {_h(e.thesis[:50])}")

    if len(lines) <= 2:
        # Only the header + "no data" line landed — send a "quiet week" note.
        lines.append("Quiet week — no journal activity, nothing to review.")
    lines.append(_FOOTER)
    msg = "\n".join(lines)

    if dispatch(msg, subject=f"Weekly Digest — week of {today}"):
        _mark_fired(state, key, today)
        return 1
    return 0


# ─────────────────────────────────────────────────────────────────────────────
# Main — mode-based dispatch
#
# Modes:
#   default              — the original 15-min market-alerts cadence
#                          (price CSV + portfolio holdings + VIX + Nifty trend)
#   morning-digest       — 09:00 IST daily: delivery top-picks digest
#   intraday-watchlist   — 09:20 IST daily: intraday framing of top picks
#   momentum             — every 30 min market hours: momentum opportunities
#   portfolio-posture    — 14:00 IST daily: Angel One holdings posture
#   weekly-digest        — 09:00 IST Sunday: week-ahead summary
#   test                 — diagnostic; proves both channels deliver
#
# --force skips the market-hours guard for local/manual runs.
# ─────────────────────────────────────────────────────────────────────────────

def _catalyst_live(state: dict, today: str) -> int:
    """Results / announcement-driven BUY and SELL calls during market hours.
    Isolated so a failure here can never stop the other checks in the run."""
    try:
        from alerts.catalyst_alerts import check_catalyst_live
        return int(check_catalyst_live(state, today) or 0)
    except Exception as e:
        print(f"[catalyst] live check failed: {type(e).__name__}: {e}")
        return 0


def _movers_radar(state: dict, today: str) -> int:
    """Intraday movers radar (all NSE gainers by market-cap tier). Isolated like _catalyst_live."""
    try:
        from alerts.movers_alerts import check_movers_radar
        return int(check_movers_radar(state, today) or 0)
    except Exception as e:
        print(f"[movers] radar check failed: {type(e).__name__}: {e}")
        return 0


def _holding_guard(state: dict, today: str) -> int:
    """Holdings: sharp falls and bad filings only (independent of ALERT_HOLDINGS)."""
    try:
        from alerts.movers_alerts import check_holding_guard
        return int(check_holding_guard(state, today) or 0)
    except Exception as e:
        print(f"[holding-guard] check failed: {type(e).__name__}: {e}")
        return 0


_RELAY_HEARTBEAT_KEY = "live_quotes_heartbeat"
_RELAY_STALE_S = 600


def check_relay_heartbeat(state: dict, today: str, now: datetime.datetime | None = None,
                          market_open: bool | None = None) -> int:
    """One Telegram warning a day when the price relay (scripts/price_relay.py) has stopped:
    market open and its heartbeat older than 10 minutes. No heartbeat ever = relay not set up
    yet, so nothing is sent. Never raises."""
    try:
        if not (market_open if market_open is not None else _is_market_hours()):
            return 0
        import trade_store as store
        hb = store.kv_get(_RELAY_HEARTBEAT_KEY, None, user_id="_system")
        if not isinstance(hb, dict) or not hb.get("ts"):
            return 0
        ts = datetime.datetime.fromisoformat(str(hb["ts"]).replace("Z", "+00:00"))
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=datetime.timezone.utc)
        now = (now or datetime.datetime.now(_IST)).astimezone(_IST)
        if (now - ts).total_seconds() <= _RELAY_STALE_S:
            return 0
        key = "relay_stale"
        if _already_fired(state, key, today):
            return 0
        at = ts.astimezone(_IST)
        when = at.strftime("%H:%M") if at.date() == now.date() else at.strftime("%H:%M on %d %b")
        err = str(hb.get("last_error") or "").strip()
        msg = (f"⚠️ <b>Live price relay stopped at {when}</b> — prices come from the other "
               "sources (Upstox, NSE or Yahoo)." + (f"\nLast error: {_h(err[:120])}" if err else ""))
        if send_telegram(msg, model=True):
            _mark_fired(state, key, today)
            return 1
    except Exception as e:                                  # noqa: BLE001
        print(f"[relay] heartbeat check failed: {type(e).__name__}: {e}")
    return 0


_UPSTOX_WARN_DAYS = 14


def _upstox_expiry(token: str) -> datetime.date | None:
    """The day the Upstox key stops working, read from the key itself; None when unreadable."""
    try:
        import base64
        part = token.split(".")[1]
        exp = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))["exp"]
        return datetime.datetime.fromtimestamp(float(exp), _IST).date()
    except Exception:                                       # noqa: BLE001
        return None


def check_upstox(state: dict, today: str, market_open: bool | None = None) -> int:
    """Telegram, once a day: Upstox gave no price on two runs in a row, or its key is within
    two weeks of running out. Never raises; says nothing where no key is set up."""
    try:
        if not (market_open if market_open is not None else _is_market_hours()):
            return 0
        from data import upstox_fetcher as up
        if not up.is_configured():
            return 0
        sent = 0
        end = _upstox_expiry(up._token())
        left = (end - datetime.date.fromisoformat(today)).days if end else None
        if left is not None and left <= _UPSTOX_WARN_DAYS and not _already_fired(state, "upstox_expiry", today):
            if send_telegram(f"🔑 <b>Your Upstox price key runs out on {end:%d %b %Y}</b>\n"
                             "Make a new Analytics Token in Upstox (Developer Apps) before then."):
                _mark_fired(state, "upstox_expiry", today)
                sent += 1
        if up.get_batch_quotes(["RELIANCE.NS"]):
            state.pop("upstox_down", None)
            return sent
        if state.get("upstox_down") != today:   # first miss: wait for the next run
            state["upstox_down"] = today
            return sent
        if _already_fired(state, "upstox_stopped", today):
            return sent
        from data import nse_mcp
        backup = "NSE (1-3 min behind)" if nse_mcp.get_quote("RELIANCE") else "Yahoo (can be 15 min behind)"
        why = str(up.last_error().get("reason") or "").strip()
        if send_telegram(f"⚠️ <b>Upstox live prices stopped</b> · {_now_hm()}\n"
                         f"Prices now come from {backup}."
                         + (f"\nReason: {_h(why[:120])}" if why else "")
                         + ("\nIf it says 401 or 403, the key needs renewing." if why else "")):
            _mark_fired(state, "upstox_stopped", today)
            sent += 1
        return sent
    except Exception as e:                                  # noqa: BLE001
        print(f"[upstox] check failed: {type(e).__name__}: {e}")
        return 0


def _parse_mode(argv: list[str]) -> str:
    for a in argv:
        if a.startswith("--mode="):
            return a.split("=", 1)[1].strip().lower()
    return "default"


def main() -> int:
    force        = "--force" in sys.argv
    clear_today  = "--clear-today" in sys.argv
    mode         = _parse_mode(sys.argv)

    # Propagate --force into the module-level dedup-bypass flag so every
    # _already_fired() call in this run returns False and every
    # _mark_fired() call is a no-op. See _FORCE_SEND above for why.
    global _FORCE_SEND
    _FORCE_SEND = force

    # --clear-today: wipe today's dedup entries from the state file BEFORE
    # this run's own state pruning. Use this exactly once after a stale
    # manual-test dedup entry has starved a real scheduled fire — after
    # which the fix above (dedup bypass on --force) prevents recurrence.
    if clear_today:
        try:
            _today_iso = datetime.datetime.now(_IST).strftime("%Y-%m-%d")
            _existing = _load_state()
            _wiped    = {k: v for k, v in _existing.items() if v != _today_iso}
            _dropped  = len(_existing) - len(_wiped)
            _save_state(_wiped, merge=False)
            print(f"[clear-today] dropped {_dropped} state entries for {_today_iso}")
        except Exception as _e:
            print(f"[clear-today] failed: {_e}")

    # morning-digest fires pre-market (09:00 IST); portfolio-posture can also
    # run after-hours (holdings LTP is snapshot-based from Angel One's last
    # trade). Test mode must ALWAYS run — its whole purpose is diagnostics.
    # Other modes still enforce the market-hours guard unless --force.
    _bypass_market_hours = (
        "morning-digest", "portfolio-posture", "test", "test-verdict", "test-digest",
        "test-posture",
        "weekly-digest", "intraday-watchlist", "tomorrow-watchlist", "weekly-scorecard",
        "catalyst-preopen", "why-moved", "eod-scorecard", "news-evening",
    )
    if mode not in _bypass_market_hours and not force and not _is_market_hours():
        print(f"[main mode={mode}] outside NSE market hours — nothing to do.")
        return 0
    if not force and not _in_send_window(mode):
        _lo, _hi = _SEND_WINDOWS[mode]
        print(f"[main mode={mode}] {datetime.datetime.now(_IST):%H:%M} IST is outside its "
              f"{_lo:%H:%M}–{_hi:%H:%M} send window — late trigger, skipping.")
        return 0

    today = datetime.datetime.now(_IST).strftime("%Y-%m-%d")
    state = _prune_state(_load_state(), today)

    total = 0
    if mode == "morning-digest":
        total += check_delivery_digest(state, today)
    elif mode == "intraday-watchlist":
        total += check_intraday_watchlist(state, today)
    elif mode == "momentum":
        # Retired 17 Nov (owner: "momentum leaders are not needed"). The every-30-minute
        # trigger still calls this mode; it now sends nothing. check_momentum_opportunities
        # stays for the Markets page's own scan.
        print("[momentum] digest retired — nothing sent")
    elif mode == "eod-scorecard":
        total += check_eod_scorecard(state, today)
    elif mode == "portfolio-posture":
        total += check_portfolio_posture(state, today, always="--always" in sys.argv)
    elif mode == "weekly-digest":
        total += check_weekly_digest(state, today)
    elif mode == "tomorrow-watchlist":
        total += check_tomorrow_watchlist(state, today)
    elif mode == "weekly-scorecard":
        total += check_weekly_scorecard(state, today)
    elif mode == "catalyst-preopen":
        from alerts.catalyst_alerts import check_catalyst_preopen
        total += check_catalyst_preopen(state, today)
    elif mode == "why-moved":
        from alerts.catalyst_alerts import check_why_moved
        total += check_why_moved(state, today)
    elif mode == "filings-enrich":
        from alerts.filings_enrich import run
        total += run()
    elif mode == "news-evening":
        from alerts.news_evening import run as news_evening
        total += news_evening(state, today)
    elif mode == "filings":
        from alerts.filings_alerts import check_filings
        total += check_filings(state, today)
    elif mode == "test":
        total += check_test_alert(state, today)
    elif mode == "test-verdict":
        total += check_test_verdict_alert(state, today)
    elif mode == "test-digest":
        total += check_test_digest(state, today)
    elif mode == "test-posture":
        total += check_portfolio_posture(state, today, test=True)
    else:   # default
        _counts = {
            "price":     check_price_alerts(state, today),
            "portfolio": check_portfolio_alerts(state, today) if _holding_alerts_on() else 0,
            "opening":   check_opening_update(state, today),
            "moves":     check_pick_moves(state, today),
            # 15:15 "Digest picks today" retired 17 Nov: the 16:00 end-of-day check
            # (--mode=eod-scorecard) covers the digest picks plus every BUY call.
            "verdicts":  check_verdict_alerts(state, today),
            "vix":       check_vix_regime(state, today),
            "nifty":     check_nifty_trend(state, today),
            "catalyst":  _catalyst_live(state, today),
            "movers":    _movers_radar(state, today),
            "guard":     _holding_guard(state, today),
            "paper":     check_paper_targets(state, today),
            "rebuy":     check_rebuy_watch(state, today),
            "relay":     check_relay_heartbeat(state, today),
            "upstox":    check_upstox(state, today),
        }
        print("[main] per-check: " + ", ".join(f"{k}={v}" for k, v in _counts.items()))
        total += sum(_counts.values())

    _save_state(state)
    print(f"[main mode={mode}] done — {total} alert(s) sent.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
