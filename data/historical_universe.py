"""Point-in-time Nifty 500 membership (pure: no Streamlit, no network).

Reads data/historical/nifty500_membership.csv (symbol, start_date, end_date; blank end = still a member,
built by data/historical/build_membership.py). Symbols are the LATEST NSE symbol, so a renamed company
is one continuous row, not an exit plus an entry.

    members_on("2019-06-28") -> sorted symbols that were in the index on that day
    all_symbols_ever()       -> every symbol that was a member at any time (current + removed)
"""
from __future__ import annotations

import csv
import datetime as dt
import functools
import os
from typing import List, Optional, Tuple

DEFAULT_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "historical", "nifty500_membership.csv")


@functools.lru_cache(maxsize=4)
def _load(path: str) -> Tuple[Tuple[str, dt.date, Optional[dt.date]], ...]:
    out = []
    with open(path, newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            end = r["end_date"].strip()
            out.append((r["symbol"].strip(), dt.date.fromisoformat(r["start_date"].strip()),
                        dt.date.fromisoformat(end) if end else None))
    return tuple(out)


def _to_date(d) -> dt.date:
    if isinstance(d, str):
        return dt.date.fromisoformat(d[:10])
    return d.date() if isinstance(d, dt.datetime) else d  # pandas Timestamp is a datetime subclass


def members_on(date, path: str = DEFAULT_PATH) -> List[str]:
    """Symbols in the index on `date` (inclusive of both start and end day), sorted."""
    d = _to_date(date)
    return sorted({s for s, a, b in _load(path) if a <= d and (b is None or d <= b)})


def all_symbols_ever(path: str = DEFAULT_PATH) -> List[str]:
    return sorted({s for s, _, _ in _load(path)})
