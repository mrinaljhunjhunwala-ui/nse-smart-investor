"""alerts/layout.py — how every Telegram / Gmail alert is laid out (owner, 28 Dec 2026: the messages
ran together, "there is no spacing"). Pure text in, text out; applied once in check_alerts.dispatch,
so each check keeps building its plain lines and no check has its own spacing.

  * a blank line after the title, between stocks, between sections and before the closing note
  * one stock = one block: its name and price on top, then one short bullet per detail
  * a coloured dot on the action word: 🟢 buy, 🟡 wait / hold, 🔴 sell / avoid
"""
from __future__ import annotations

import html
import re

_DOTS = {"STRONG BUY": "🟢", "BUY": "🟢", "ADD": "🟢", "WATCH": "🟡", "HOLD": "🟡", "TRIM": "🟠",
         "SELL": "🔴", "AVOID": "🔴"}
_STOCK = re.compile(r"^(?P<pre>[^<]{0,16})<b>(?P<sym>[^<]+)</b>(?P<rest>.*)$")
_SHORT = 40      # visible characters: a longer line wraps on a phone, so it gets its own paragraph
_HEAD_MAX = 45   # a longer first detail moves under the name


def _seen(s: str) -> str:
    """The text as read on the phone: no tags, no entities."""
    return html.unescape(re.sub(r"<[^>]+>", "", s)).strip()


def _bullets(text: str) -> list:
    out = []
    for part in (p.strip() for p in text.split(" · ")):
        if part:
            mark = "" if part[0] in "→↻▲▼" else "• "
            out.append(mark + part[0].upper() + part[1:])
    return out


def _stock_block(line: str) -> "list | None":
    """The lines of one stock's block, or None when `line` is not about one stock."""
    m = _STOCK.match(line)
    if not m or not re.fullmatch(r"[A-Z0-9][A-Z0-9&\-]*", _seen(m["sym"])) or m["rest"].lstrip().startswith(","):
        return None
    word = m["pre"].strip()
    dot = _DOTS.get(word)
    head = (f"{dot} {word}  " if dot else m["pre"]) + f"<b>{m['sym']}</b>"
    first, _, rest = m["rest"].strip().partition(" · ")
    if first and len(_seen(first)) <= _HEAD_MAX:
        return [f"{head}  {first}", *_bullets(rest)]
    return [head, *_bullets(m["rest"].strip())]


def roomy(text: str) -> str:
    """`text` with one blank line between blocks. Words, numbers and tags are not changed."""
    lines = [ln.rstrip() for ln in str(text or "").splitlines() if ln.strip()]
    if not lines:
        return str(text or "")
    blocks, stock = [[lines[0]]], False
    for ln in lines[1:]:
        if ln.startswith("   ") and len(blocks) > 1:      # a detail of the line above it
            blocks[-1] += _bullets(ln.strip())
            continue
        block = _stock_block(ln.strip())
        prev = blocks[-1][-1]
        if block:
            blocks.append(block)
        elif len(blocks) == 1 or stock or ln.lstrip().startswith("<") or max(len(_seen(ln)), len(_seen(prev))) > _SHORT:
            blocks.append([ln.strip()])
        else:
            blocks[-1].append(ln.strip())
        stock = bool(block)
    return "\n\n".join("\n".join(b) for b in blocks)
