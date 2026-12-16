"""Information-only hints on lab picks: how long stocks like this were worth holding, and tonight's news.

Neither changes any score or any book's rules. Pure: no Streamlit, no storage.
  * hold_hint: from data/holding_windows.json, a copy of the 13 Dec 2026 face-off's Part F table (weekly
    Nifty 500 replay, Dec 2017 - Dec 2026, lead over the average stock after a 0.6% round-trip cost). A
    window counts only if the study marked it reliable: t above 2 overall and positive in both halves.
  * news_badge: the evening news reader's saved ratings (data/news_log.py rows). 🔴 bad news is kept for
    30 days (in the 2-year news test such stocks were still about 3% behind the average stock a month
    later); 🟢 good news only until the next evening run, as on Tomorrow's Watchlist.
"""
from __future__ import annotations

import datetime as _dt
import json
import os
from functools import lru_cache

WINDOWS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "holding_windows.json")
WINDOWS = (("2w", "2 weeks"), ("1m", "1 month"), ("2m", "2 months"), ("3m", "3 months"), ("4m", "4 months"))
GOOD_DAYS, BAD_DAYS = 4, 30
NEWS_NOTE = ("🔴 = bad news in the last 30 days (for example weak results): in a 2-year test such stocks were "
             "still about 3% behind the average stock a month later, so think twice before buying. "
             "🟢 = good news tonight: by the next morning's open it was mostly already in the price. "
             "Information only: neither changes the score.")


@lru_cache(maxsize=1)
def _rows() -> dict:
    with open(WINDOWS_FILE, encoding="utf-8") as f:
        return {(r["score"], r["band"], str(r["stage"])): r for r in json.load(f)["rows"]}


def band(total) -> str | None:
    """The study's bands for the lab and steady-rise scores (0-100)."""
    if total is None:
        return None
    t = float(total)
    return "85+" if t >= 85 else "70-85" if t >= 70 else "55-70" if t >= 55 else "40-55" if t >= 40 else "<40"


def current_band(total) -> str | None:
    """The study's bands for the main app's 0-90 score."""
    if total is None:
        return None
    t = float(total)
    return ("STRONG BUY 80+" if t >= 80 else "BUY 65-80" if t >= 65 else "WATCHLIST 52-65" if t >= 52
            else "HOLD 40-52" if t >= 40 else "CAUTION 25-40" if t >= 25 else "EXIT <25")


def lab_row(snap, ticker: str, today: _dt.date, max_age_days: int = 4) -> dict | None:
    """One stock's row from the lab's saved nightly scan (lab kv lab_scan_latest), with its date as "as_of".
    None when the scan is missing, malformed, older than max_age_days (the lab's own limit) or lacks the stock."""
    try:
        age = (today - _dt.date.fromisoformat(str(snap["date"])[:10])).days
        rows = snap["rows"]
        want = str(ticker).upper().removesuffix(".NS") + ".NS"
        row = next(r for r in rows if isinstance(r, dict) and str(r.get("ticker", "")).upper() == want)
    except Exception:
        return None
    return {**row, "as_of": str(snap["date"])[:10]} if 0 <= age <= max_age_days else None


def agree_line(main_label: str, lab_label: str) -> str:
    """'Both say BUY.' or 'Main says BUY, Lab says WATCH.'"""
    return f"Both say {main_label}." if main_label == lab_label else f"Main says {main_label}, Lab says {lab_label}."


def _reliable(r: dict, w: str) -> bool:
    t, a, b = (r.get(f"{w} {k}") for k in ("t", "tA", "tB"))
    return None not in (t, a, b) and t > 2 and a > 0 and b > 0


def _span(ws: list) -> str:
    """'4 months', '2–4 months', '2 weeks to 1 month'; windows that are not next to each other are listed."""
    keys = [w for w, _ in WINDOWS]
    names = [dict(WINDOWS)[w] for w in ws]
    if len(ws) == 1:
        return names[0]
    if [keys.index(w) for w in ws] != list(range(keys.index(ws[0]), keys.index(ws[-1]) + 1)):
        return ", ".join(names[:-1]) + " and " + names[-1]
    lo, hi = names[0].split(), names[-1].split()
    return f"{lo[0]}–{names[-1]}" if lo[1].rstrip("s") == hi[1].rstrip("s") else f"{names[0]} to {names[-1]}"


def hold_hint(total, stage=None, score: str = "lab") -> str | None:
    """One plain sentence (or two) for a lab ("lab"), steady-rise ("third") or main ("current") score;
    None if no band."""
    b = current_band(total) if score == "current" else band(total)
    if b is None:
        return None
    rows = _rows()
    r = rows.get((score, b, str(stage)))
    if r is None or r.get("thin"):
        r = rows.get((score, b, "all"))
    if r is None:
        return None
    good = [w for w, _ in WINDOWS if _reliable(r, w)]
    if not good:
        return ("No holding period beat the average stock reliably for stocks like this (past 9 years, "
                "after costs), so the past gives no guide here.")
    best = max(good, key=lambda w: r[f"{w} excess %"])
    txt = (f"Stocks like this beat the average stock most when held {_span(good)}"
           + (" (the longest hold the study tested)" if best == WINDOWS[-1][0] else "")
           + f": {r[f'{best} excess %']:+.1f}% ahead of it after costs"
           + (f" at {dict(WINDOWS)[best]}" if len(good) > 1 else "") + ", over the past 9 years.")
    ahead = [w for w, _ in WINDOWS if w not in good and (r.get(f"{w} excess %") or 0) > 0
             and (r.get(f"{w} tA") or 0) > 0 and (r.get(f"{w} tB") or 0) > 0]
    if ahead:
        txt += f" At {_span(ahead)} they were ahead too, but not reliably."
    if (r.get("2w excess %") or 0) <= 0 and not _reliable(r, "1m"):
        txt += " Under 1 month, charges ate the gain."
    worst = r.get(f"{best} worst10 %")
    if worst is not None:
        txt += f" About 1 in 10 still fell more than {abs(worst):.0f}% over that time."
    return txt


def news_badge(rows: list, symbol: str, today: _dt.date) -> tuple | None:
    """("🔴" or "🟢", reason) for a stock from the news reader's rows, or None. symbol: 'TCS' or 'TCS.NS'."""
    sym = str(symbol).upper().removesuffix(".NS").removesuffix(".BO")
    latest = {}
    for r in rows or []:
        if str(r.get("symbol", "")).upper() != sym or r.get("rating") not in ("good", "bad"):
            continue
        try:
            age = (today - _dt.date.fromisoformat(str(r.get("date"))[:10])).days
        except ValueError:
            continue
        if 0 <= age <= (BAD_DAYS if r["rating"] == "bad" else GOOD_DAYS):
            if r["rating"] not in latest or str(r.get("date")) > str(latest[r["rating"]].get("date")):
                latest[r["rating"]] = r
    pick = latest.get("bad") or latest.get("good")   # a recent warning outweighs good news
    if not pick:
        return None
    return ("🔴" if pick["rating"] == "bad" else "🟢", str(pick.get("reason") or "").strip())
