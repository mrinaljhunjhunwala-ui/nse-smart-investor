"""alerts/filings_enrich.py — read the PDFs of saved filings and write what they mean (VM job `filings`).

For each saved filing of an important kind (board outcome, results, dividend...) not yet read:
download the PDF, take the first pages' text, pull plain facts by rule (analysis/filing_facts.py), then,
if the Claude Code CLI is logged in on the VM (owner's Pro plan, no API billing — same login as the day
report), ask it for a two-line plain-words meaning. No CLI or no PDF reader = facts only; the row is
still marked read so a bad PDF is not retried every hour. Never raises.
"""
from __future__ import annotations

import io
import os
import re
import subprocess
from typing import List

MAX_PER_RUN = 8
MAX_PAGES = 4
MAX_CHARS = 6000
ANALYST_HOME = os.environ.get("NSE_ANALYST_HOME", "/var/lib/nse-analyst")
_WORTH = re.compile(r"board meeting|result|dividend|bonus|split|buy-?back|merger|amalgamation|acquisition|"
                    r"fund ?raising|rights issue|order|rating|default|resign", re.I)
PROMPT = ("You explain one stock-exchange filing to an Indian retail investor who is not a trader. "
          "In at most 2 short plain sentences say what the company announced and what it means for a "
          "shareholder (good, bad or routine). Use only the text given; if the text does not say what "
          "was decided, say 'The decision is not in the text.' No advice, no jargon.")


def worth_reading(row: dict) -> bool:
    from analysis.filing_facts import is_vague
    return bool(str(row.get("url", "")).lower().endswith(".pdf")
                and (is_vague(row.get("category")) or _WORTH.search(f"{row.get('category')} {row.get('detail')}")))


def pdf_text(url: str) -> str:
    """First pages of a PDF as text; '' when it cannot be fetched or read."""
    try:
        from pypdf import PdfReader

        from data.nse_corp_info import _ensure_session
        r = _ensure_session().get(url, timeout=30)
        if getattr(r, "status_code", None) != 200:
            return ""
        pages = PdfReader(io.BytesIO(r.content)).pages[:MAX_PAGES]
        return " ".join((p.extract_text() or "") for p in pages)[:MAX_CHARS]
    except Exception as e:                                  # noqa: BLE001
        print(f"[filings-enrich] could not read {url[-60:]}: {type(e).__name__}")
        return ""


def ask_claude(prompt: str, text: str, limit: int = 400, timeout: int = 180) -> str:
    """Reply of the logged-in Claude CLI on the VM; '' when it is not set up, not logged in or fails."""
    claude = os.path.join(ANALYST_HOME, ".local", "bin", "claude")
    if not text.strip() or not os.access(claude, os.X_OK):
        return ""
    try:
        p = subprocess.run([claude, "-p", "--model", "sonnet", prompt], input=text, capture_output=True,
                           text=True, timeout=timeout, cwd=ANALYST_HOME, env={**os.environ, "HOME": ANALYST_HOME})
        return p.stdout.strip()[:limit] if p.returncode == 0 else ""
    except Exception as e:                                  # noqa: BLE001
        print(f"[claude-cli] failed: {type(e).__name__}")
        return ""


def summarise(text: str) -> str:
    """Two-line meaning from the logged-in Claude CLI; '' when it is not set up or fails."""
    return ask_claude(PROMPT, text)


def enrich(rows: List[dict], read=pdf_text, explain=summarise, limit: int = MAX_PER_RUN) -> int:
    """Fill facts + summary on up to `limit` unread rows (newest first). Returns how many were read."""
    from analysis.filing_facts import extract_facts, is_vague, key_line
    n = 0
    for row in sorted(rows, key=lambda r: r.get("when", ""), reverse=True):
        if n >= limit:
            break
        if row.get("enriched"):
            continue
        n += 1
        row["enriched"] = True
        if not worth_reading(row):
            continue
        text = read(row["url"])
        row["facts"] = extract_facts(text)
        if is_vague(row.get("category")) and (line := key_line(text)):
            row["facts"].insert(0, line)
        row["summary"] = explain(text) if text else ""
    return n


def run() -> int:
    try:
        from data import filings_log
        rows = filings_log.load()
        done = enrich(rows)
        if done:
            filings_log.save(rows)
        print(f"[filings-enrich] read {done} filing(s)")
        return done
    except Exception as e:                                  # noqa: BLE001
        print(f"[filings-enrich] failed: {type(e).__name__}: {e}")
        return 0
