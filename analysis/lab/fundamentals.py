"""A few company numbers per stock for the lab's ghost-trading books, and the quality check. Pure.

scripts/lab_fundamentals.py fills the weekly cache (lab kv FUND_KEY) from Screener.in;
scripts/lab_daily.py reads it. Banks / NBFCs / insurers get ROE, P/B and P/E only: never
ROCE or debt/equity (CLAUDE.md rule 3, routed through analysis.sector_classification).
"""
from __future__ import annotations

FUND_KEY = "lab_fundamentals"
# Big-winner study (data/big_winner_rules.json "common.fundamentals"): annual figures count from
# the financial-year end + 90 days and are treated as missing once more than 575 days old.
USABLE_FROM, USABLE_TO = 90, 575


def yoy(cf, attr: str):
    """Latest annual value vs the year before, in %; None when not comparable."""
    pts = [(s.period.period_end, getattr(s, attr)) for s in cf.income_statements
           if s.period and s.period.period_end and getattr(s, attr) is not None]
    pts.sort()
    if len(pts) < 2 or pts[-2][1] <= 0 or not 270 <= (pts[-1][0] - pts[-2][0]).days <= 460:
        return None
    return (pts[-1][1] / pts[-2][1] - 1) * 100


def _annual(cf) -> list:
    """Income statements, latest first."""
    return sorted((s for s in cf.income_statements if s.period and s.period.period_end),
                  key=lambda s: s.period.period_end, reverse=True)


def _margin(inc, attr: str):
    if inc is None or not inc.revenue or getattr(inc, attr) is None:
        return None
    return getattr(inc, attr) / inc.revenue * 100


def margin_change(cf, attr: str = "operating_income"):
    """Operating margin this year minus last year, in % points; None when not comparable."""
    inc = _annual(cf)[:2]
    if len(inc) < 2 or not 270 <= (inc[0].period.period_end - inc[1].period.period_end).days <= 460:
        return None
    now, before = _margin(inc[0], attr), _margin(inc[1], attr)
    return None if now is None or before is None else now - before


def snapshot(cf, sector) -> dict | None:
    """The numbers the books use, rounded. None when the provider had nothing."""
    from analysis.fundamentals import analytics as an
    from analysis.sector_classification import classify_sector, shows_roce_and_leverage
    if cf is None or not cf.has_any_data():
        return None
    fin = not shows_roce_and_leverage(classify_sector(sector, name=cf.company_name))
    r = cf.ratios
    from analysis.research_notes import dividend_yield_pct
    out = {"roe": an.roe(cf).value, "pb": r.pb if r else None, "pe": r.pe if r else None,
           "dy": dividend_yield_pct(cf)}
    latest = (_annual(cf) or [None])[0]
    if not fin:
        out.update(sales_yoy=yoy(cf, "revenue"), op_yoy=yoy(cf, "operating_income"),
                   np_yoy=yoy(cf, "net_income"), op_margin=_margin(latest, "operating_income"),
                   op_margin_chg=margin_change(cf), net_margin=_margin(latest, "net_income"),
                   de=an.debt_to_equity(cf).value)
    out = {k: round(float(v), 2) for k, v in out.items() if v is not None}
    if out and latest is not None:
        out["fy_end"] = latest.period.period_end.isoformat()
    return dict(out, financial=fin) if out else None


def usable(f: dict | None, day) -> bool:
    """The annual figures are recent enough for the study rules (FY end + 90 to + 575 days)."""
    import datetime as _dt
    try:
        age = (day - _dt.date.fromisoformat(str(f["fy_end"])[:10])).days
    except (KeyError, TypeError, ValueError):
        return False
    return USABLE_FROM <= age <= USABLE_TO


def describe(f: dict | None) -> str:
    """One plain line of company numbers."""
    if not f:
        return "No company numbers in the weekly cache"
    bits = [("ROE", "roe", "{:.0f}%"), ("Sales", "sales_yoy", "{:+.0f}%"),
            ("Operating profit", "op_yoy", "{:+.0f}%"), ("Net profit", "np_yoy", "{:+.0f}%"),
            ("Operating margin", "op_margin", "{:.0f}%"),
            ("margin change", "op_margin_chg", "{:+.1f} pts"), ("Debt/Equity", "de", "{:.1f}"),
            ("P/E", "pe", "{:.0f}"), ("P/B", "pb", "{:.1f}")]
    line = " · ".join(f"{lab} {fmt.format(f[k])}" for lab, k, fmt in bits if f.get(k) is not None)
    return ("Bank / NBFC / insurer: " if f.get("financial") else "") + (line or "no usable numbers")
