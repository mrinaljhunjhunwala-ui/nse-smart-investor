"""analysis/news_rating.py — rate one evening's news and results 🟢 good / ⚪ routine / 🔴 bad (pure).

Rules first: a results surprise (analysis/catalysts.results_surprise) or the filing classifier gives the
rating and a one-line reason. The evening job (alerts/news_evening.py) may then ask the VM's Claude CLI
for the judgement; parse_judgement reads its reply. head_start tracks whether good news gave a head
start: next-day open gap, then 5 / 20 sessions vs the average stock. Descriptive only, never advice;
nothing here feeds the composite score.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd

from analysis.catalysts import RESULTS_DIRECTION_SCORE, classify_announcement, surprise_phrase

EMOJI = {"good": "🟢", "routine": "⚪", "bad": "🔴"}
HORIZONS = (5, 20)

PROMPT = ("You sort one evening's stock-exchange news for an Indian retail investor who is not a trader. "
          "For each numbered item say whether it is good, routine or bad news for the company's shareholders, "
          "with a reason of at most 12 plain words that uses the numbers given (for example "
          "'profit +45% YoY, sales +30%'). Use only the text given. No advice and no buy or sell words. "
          "Answer with one line per item, exactly: N | good or routine or bad | reason")


def rule_rating(item: Dict[str, Any]) -> Tuple[str, str]:
    """(rating, reason) from facts alone: results surprise score, else the filing classifier."""
    s = item.get("surprise")
    if s:
        score = float(s.get("score") or 0)
        rating = "good" if score >= RESULTS_DIRECTION_SCORE else ("bad" if score <= -RESULTS_DIRECTION_SCORE
                                                                  else "routine")
        return rating, surprise_phrase(s)
    cat = classify_announcement(item.get("category"), item.get("headline"), item.get("detail"))
    facts = "; ".join(item.get("facts") or [])
    if cat is not None and cat.direction:
        return ("good" if cat.direction > 0 else "bad"), (facts or cat.label)
    return "routine", (facts or " ".join(str(item.get("headline") or "").split())[:100])


def judgement_text(items: List[Dict[str, Any]]) -> str:
    """Numbered lines for the CLI: symbol, source, headline, rule facts."""
    out = []
    for i, it in enumerate(items, 1):
        bits = [str(it.get("symbol")), str(it.get("source")), " ".join(str(it.get("headline") or "").split())[:160]]
        if it.get("detail"):
            bits.append(" ".join(str(it["detail"]).split())[:160])
        if it.get("reason"):
            bits.append(f"facts: {it['reason']}")
        out.append(f"{i}. " + " | ".join(bits))
    return "\n".join(out)


_LINE = re.compile(r"^\s*(\d+)\s*[.):|-]?\s*\|?\s*(good|routine|bad)\b\s*[|:,-]?\s*(.*)$", re.I)


def parse_judgement(text: str, n: int) -> Dict[int, Tuple[str, str]]:
    """{item number: (rating, reason)} from the CLI reply; lines that don't parse are skipped."""
    out: Dict[int, Tuple[str, str]] = {}
    for line in (text or "").splitlines():
        m = _LINE.match(line.replace("*", ""))
        if m and 1 <= int(m.group(1)) <= n:
            out[int(m.group(1))] = (m.group(2).lower(), m.group(3).strip(" |")[:120])
    return out


def forward_moves(bars: Optional[pd.DataFrame], day: str) -> Dict[str, Optional[float]]:
    """Next-session open gap and 5 / 20-session close returns (%) from the close of `day`, from daily
    bars (Open, Close; date index). A value is None until its session has traded."""
    out: Dict[str, Optional[float]] = {"gap_pct": None, **{f"ret_{h}d": None for h in HORIZONS}}
    if bars is None or bars.empty or not {"Open", "Close"} <= set(bars.columns):
        return out
    b = bars[["Open", "Close"]].copy()
    idx = pd.to_datetime(b.index)
    b.index = (idx.tz_localize(None) if idx.tz is not None else idx).normalize()
    b = b[~b.index.duplicated(keep="last")].sort_index().dropna()
    d = pd.Timestamp(day)
    base = b[b.index <= d]
    after = b[b.index > d]
    if base.empty or float(base["Close"].iloc[-1]) <= 0:
        return out
    c0 = float(base["Close"].iloc[-1])
    if len(after):
        out["gap_pct"] = round((float(after["Open"].iloc[0]) / c0 - 1) * 100, 2)
    for h in HORIZONS:
        if len(after) >= h:
            out[f"ret_{h}d"] = round((float(after["Close"].iloc[h - 1]) / c0 - 1) * 100, 2)
    return out


def head_start(rows: List[Dict[str, Any]]) -> pd.DataFrame:
    """One line per rating: items, share and average of next-open gaps, and 5 / 20-session returns
    minus the average stock over the same days (only rows with both numbers count)."""
    cols = ["Rating", "Items", "Gapped up next open", "Avg open gap %",
            "5 days vs average stock %", "20 days vs average stock %"]
    df = pd.DataFrame(rows or [])
    if df.empty or "rating" not in df.columns:
        return pd.DataFrame(columns=cols)
    for c in ("gap_pct", *(f"ret_{h}d" for h in HORIZONS), *(f"ew_{h}d" for h in HORIZONS)):
        df[c] = pd.to_numeric(df[c], errors="coerce") if c in df.columns else float("nan")
    out = []
    for r in ("good", "routine", "bad"):
        g = df[df["rating"] == r]
        if g.empty:
            continue
        gap = g["gap_pct"].dropna()
        row = {"Rating": f"{EMOJI[r]} {r}", "Items": int(len(g)),
               "Gapped up next open": f"{int((gap > 0).sum())} of {len(gap)}" if len(gap) else "—",
               "Avg open gap %": round(float(gap.mean()), 2) if len(gap) else None}
        for h in HORIZONS:
            e = (g[f"ret_{h}d"] - g[f"ew_{h}d"]).dropna()
            row[f"{h} days vs average stock %"] = round(float(e.mean()), 2) if len(e) else None
        out.append(row)
    return pd.DataFrame(out, columns=cols)


MIN_MARKS = 30          # below this many marks with a result, a rating reads "too early"


def mark_grades(rows: List[Dict[str, Any]]) -> pd.DataFrame:
    """For Verdict Calibration: one line per rating with the 5 / 20-session move against the average
    stock, shown only once MIN_MARKS marks have that result."""
    cols = ["Mark", "Marks", *(f"{h} days later vs average stock" for h in HORIZONS)]
    df = pd.DataFrame(rows or [])
    if df.empty or "rating" not in df.columns:
        return pd.DataFrame(columns=cols)
    for c in (*(f"ret_{h}d" for h in HORIZONS), *(f"ew_{h}d" for h in HORIZONS)):
        df[c] = pd.to_numeric(df[c], errors="coerce") if c in df.columns else float("nan")
    out = []
    for r in ("good", "routine", "bad"):
        g = df[df["rating"] == r]
        row = {"Mark": f"{EMOJI[r]} {r}", "Marks": int(len(g))}
        for h in HORIZONS:
            e = (g[f"ret_{h}d"] - g[f"ew_{h}d"]).dropna()
            row[f"{h} days later vs average stock"] = (
                f"{e.mean():+.1f} points ({len(e)} marks)" if len(e) >= MIN_MARKS
                else f"Too early ({len(e)} of {MIN_MARKS})")
        out.append(row)
    return pd.DataFrame(out, columns=cols)
