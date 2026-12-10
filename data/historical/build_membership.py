"""Rebuild data/historical/nifty500_membership.csv + symbol_changes.csv (offline, run by hand).

Inputs (all public NSE / NSE Indices files, fetched once into a scratch dir):
  pdf_dir/NIFTY_500_<Mon><Year>.pdf  month-end constituents, niftyindices.com
                                     /Indices_-_Market_Capitalisation_and_Weightage/indices_data<Mon><Year>.zip
  csv_dir/<YYYYMMDD>.csv             ind_nifty500list.csv copies from the Internet Archive (Wayback)
  symbolchange.csv                   nsearchives.nseindia.com/content/equities/symbolchange.csv
  current                            data/nse_index_constituents.csv (NIFTY50+NEXT50+MIDCAP150+SMALLCAP250)

Usage: py data/historical/build_membership.py <pdf_dir> <csv_dir> <symbolchange.csv>

shortcut: between snapshots we only know "in at A, out at B"; gaps over 45 days use the midpoint,
shorter gaps use first/last-seen. Upgrade if NSE ever republishes the semi-annual change notices.
"""
from __future__ import annotations

import csv
import datetime as dt
import glob
import gzip
import io
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
_ROW = re.compile(r"^([A-Z0-9&\-]+)\s+.+?\s[\d.,]+\s+[\d.]+\s*$")  # SYMBOL name industry price weight
_DATE = re.compile(r"Constituents of NIFTY 500\s+([A-Za-z]+)\s+(\d{1,2}),\s*(\d{4})", re.I)


def parse_pdf(path: str) -> tuple[dt.date, set[str]]:
    import pypdf
    syms: set[str] = set()
    day = None
    for page in pypdf.PdfReader(path).pages:
        text = page.extract_text() or ""
        m = _DATE.search(text)
        if m and day is None:
            day = dt.datetime.strptime(f"{m.group(1)[:3]} {m.group(2)} {m.group(3)}", "%b %d %Y").date()
        for line in text.splitlines():
            r = _ROW.match(line.strip())
            if r and r.group(1) != "Symbol":
                syms.add(r.group(1))
    if day is None:
        raise ValueError(f"no date in {path}")
    return day, syms


def parse_csv(path: str) -> tuple[dt.date, set[str]]:
    raw = open(path, "rb").read()
    if raw[:2] == b"\x1f\x8b":
        raw = gzip.decompress(raw)
    rows = csv.DictReader(io.StringIO(raw.decode("utf-8", "replace")))
    stamp = os.path.basename(path)[:8]
    return dt.datetime.strptime(stamp, "%Y%m%d").date(), {r["Symbol"].strip() for r in rows if r.get("Symbol")}


def load_changes(path: str) -> list[tuple[str, str, dt.date]]:
    out = []
    for r in csv.DictReader(open(path, encoding="utf-8", errors="replace")):
        try:
            d = dt.datetime.strptime(r["EFFECTIVE DATE"].strip().title(), "%d-%b-%Y").date()
        except ValueError:
            continue
        o, n = r["OLD SYMBOL"].strip(), r["NEW SYMBOL"].strip()
        if o and n and o != n:
            out.append((o, n, d))
    return sorted(out, key=lambda x: x[2])


def canon(sym: str, on: dt.date, changes: list[tuple[str, str, dt.date]]) -> str:
    """Follow renames that happened after `on` to the latest symbol (a symbol reused later is left alone)."""
    cur, since = sym, on
    for _ in range(10):
        nxt = next(((n, d) for o, n, d in changes if o == cur and d > since), None)
        if not nxt:
            break
        cur, since = nxt
    return cur


def build(snaps: list[tuple[dt.date, set[str], str]], first_day: dt.date):
    snaps = sorted(snaps, key=lambda s: s[0])
    rows = []
    for sym in sorted(set().union(*(s[1] for s in snaps))):
        present = [sym in s[1] for s in snaps]
        i = 0
        while i < len(snaps):
            if not present[i]:
                i += 1
                continue
            j = i
            while j + 1 < len(snaps) and present[j + 1]:
                j += 1
            tags = {snaps[i][2], snaps[j][2]}
            if i == 0:
                start = first_day
            else:
                a, b = snaps[i - 1][0], snaps[i][0]
                start, tags = (b, tags) if (b - a).days <= 45 else (a + (b - a) / 2, tags | {"midpoint"})
            if j == len(snaps) - 1:
                end = ""
            else:
                a, b = snaps[j][0], snaps[j + 1][0]
                end, tags = (a, tags) if (b - a).days <= 45 else (a + (b - a) / 2, tags | {"midpoint"})
            rows.append((sym, start, end, "+".join(sorted(tags))))
            i = j + 1
    return rows


def main(pdf_dir: str, csv_dir: str, change_csv: str) -> None:
    changes = load_changes(change_csv)
    raw = [(*parse_pdf(p), "nse_monthly_pdf") for p in sorted(glob.glob(os.path.join(pdf_dir, "*.pdf")))]
    raw += [(*parse_csv(p), "wayback_csv") for p in sorted(glob.glob(os.path.join(csv_dir, "*.csv")))]
    now_csv = os.path.join(ROOT, "data", "nse_index_constituents.csv")
    cur = {r["Symbol"].strip() for r in csv.DictReader(open(now_csv, encoding="utf-8"))
           if r["Index"] in ("NIFTY50", "NEXT50", "MIDCAP150", "SMALLCAP250")}
    raw.append((dt.date.today(), cur, "current_list"))
    # when a monthly PDF and a Wayback CSV fall in the same month, keep the PDF (exact month-end)
    snaps, seen = [], set()
    # PDFs first (oldest first); then Wayback/current, newest first so the latest snapshot of a month wins
    pdfs = sorted(r for r in raw if r[2] == "nse_monthly_pdf")
    rest = sorted((r for r in raw if r[2] != "nse_monthly_pdf"), key=lambda r: r[0], reverse=True)
    for d, s, tag in pdfs + rest:
        if (d.year, d.month) in seen and tag != "nse_monthly_pdf":
            continue
        seen.add((d.year, d.month))
        snaps.append((d, {canon(x, d, changes) for x in s if not x.startswith("DUMMY")}, tag))
    for d, s, tag in sorted(snaps, key=lambda x: x[0]):
        print(d, tag, len(s))
    rows = build(snaps, first_day=min(s[0] for s in snaps))
    out = os.path.join(HERE, "nifty500_membership.csv")
    with open(out, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["symbol", "start_date", "end_date", "source"])
        for sym, s, e, src in rows:
            w.writerow([sym, s, e, src])
    used = {r[0] for r in rows}
    with open(os.path.join(HERE, "symbol_changes.csv"), "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["old_symbol", "new_symbol", "effective_date"])
        for o, n, d in changes:
            if n in used or canon(n, d, changes) in used:
                w.writerow([o, n, d])
    print(len(rows), "intervals,", len(used), "symbols ->", out)


if __name__ == "__main__":
    main(*sys.argv[1:4])
