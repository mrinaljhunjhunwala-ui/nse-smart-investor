"""analysis/filing_facts.py — pull the plain facts out of a filing's PDF text (no AI, pure).

Only things a rule can read safely: dividend per share, record date, bonus / split / buyback, and that
results were approved. Anything else is left to the written summary (alerts/filings_enrich.py)."""
from __future__ import annotations

import re
from typing import List

_AMT = r"(?:rs\.?|inr|₹)\s*([0-9][0-9,]*(?:\.[0-9]+)?)"
_DIV = re.compile(r"(interim|final|special)?\s*dividend[^.]{0,120}?" + _AMT
                  + r"[^.]{0,40}?per\s+(?:equity\s+)?share", re.I)
_DIV2 = re.compile(_AMT + r"[^.]{0,30}?per\s+(?:equity\s+)?share[^.]{0,80}?dividend", re.I)
_RECORD = re.compile(r"record date[^.]{0,60}?(\d{1,2}[ -/.][A-Za-z0-9]{2,9}[ -/.,]+\d{2,4})", re.I)
_BONUS = re.compile(r"bonus\s+(?:issue|shares?)[^.]{0,60}?"
                    r"(\d+\s*:\s*\d+|\d+\s*\(?[a-z ]*\)?\s*for\s*every\s*\d+)", re.I)


# Headings that say nothing about the content; the PDF has to be opened to know what was filed.
VAGUE_CATEGORIES = ("general updates", "updates", "general")
_KEY_LINES = (
    re.compile(r"(?:acquisition|disposal|sale|purchase) of [0-9][0-9,]* (?:equity )?shares", re.I),
    re.compile(r"(?:received|bagged|secured|awarded)\b[^.]{0,60}?\b(?:orders?|contracts?|letter of intent|"
               r"letter of award)\b[^.]{0,80}", re.I),
    re.compile(r"(?:show[- ]cause notice|search and seizure|penalty of|resignation of|default(?:ed)? (?:in|on))"
               r"[^.]{0,100}", re.I),
)


def is_vague(category: str) -> bool:
    return str(category or "").strip().lower() in VAGUE_CATEGORIES


def key_line(text: str) -> str:
    """The one line in a vaguely titled filing that matters to a shareholder (shares bought or sold, an
    order won, a notice, penalty, resignation or default); '' when there is none."""
    t = re.sub(r"\s+", " ", text or "")
    for i, rx in enumerate(_KEY_LINES):
        if m := rx.search(t):
            line = m.group(0).strip()
            return ("Promoter filing: " + line) if i == 0 and "promoter" in t.lower() else line
    return ""


def extract_facts(text: str) -> List[str]:
    t = re.sub(r"\s+", " ", text or "")
    out: List[str] = []
    m = _DIV.search(t)
    if m:
        out.append(f"{(m.group(1) or '').capitalize() + ' d' if m.group(1) else 'D'}ividend ₹{m.group(2)} per share")
    elif (m := _DIV2.search(t)):
        out.append(f"Dividend ₹{m.group(1)} per share")
    if (m := _RECORD.search(t)):
        out.append(f"Record date {m.group(1).strip()}")
    if (m := _BONUS.search(t)):
        out.append(f"Bonus {m.group(1).strip()}")
    low = t.lower()
    if re.search(r"sub-?division|stock split|split of", low):
        out.append("Stock split mentioned")
    if re.search(r"buy-?back", low):
        out.append("Buyback mentioned")
    if re.search(r"approved[^.]{0,80}(?:un-?audited|audited)[^.]{0,60}financial results", low):
        out.append("Financial results approved")
    return out
