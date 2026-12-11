"""A few company numbers per stock for the lab's ghost-trading books, and the quality check. Pure.

scripts/lab_fundamentals.py fills the weekly cache (lab kv FUND_KEY) from Screener.in;
scripts/lab_daily.py reads it. Banks / NBFCs / insurers get ROE, P/B and P/E only: never
ROCE or debt/equity (CLAUDE.md rule 3, routed through analysis.sector_classification).
"""
from __future__ import annotations

FUND_KEY = "lab_fundamentals"

# Quality momentum book, placeholder rule (11 Dec 2026). The big-winner study will deliver the
# real thresholds in D:/Kashti Claude/_offline_docs/studies/big_winner_rules.json: copy them here.
QUALITY = {"roe_min": 15.0, "sales_growth_min": 15.0, "op_growth_min": 15.0,
           "fin_roe_min": 12.0, "fin_pb_max": 4.0}


def yoy(cf, attr: str):
    """Latest annual value vs the year before, in %; None when not comparable."""
    pts = [(s.period.period_end, getattr(s, attr)) for s in cf.income_statements
           if s.period and s.period.period_end and getattr(s, attr) is not None]
    pts.sort()
    if len(pts) < 2 or pts[-2][1] <= 0 or not 270 <= (pts[-1][0] - pts[-2][0]).days <= 460:
        return None
    return (pts[-1][1] / pts[-2][1] - 1) * 100


def _margin(cf, attr: str):
    inc = max((s for s in cf.income_statements if s.period and s.period.period_end),
              key=lambda s: s.period.period_end, default=None)
    if inc is None or not inc.revenue or getattr(inc, attr) is None:
        return None
    return getattr(inc, attr) / inc.revenue * 100


def snapshot(cf, sector) -> dict | None:
    """The numbers the books use, rounded. None when the provider had nothing."""
    from analysis.fundamentals import analytics as an
    from analysis.sector_classification import classify_sector, shows_roce_and_leverage
    if cf is None or not cf.has_any_data():
        return None
    fin = not shows_roce_and_leverage(classify_sector(sector, name=cf.company_name))
    r = cf.ratios
    out = {"roe": an.roe(cf).value, "pb": r.pb if r else None, "pe": r.pe if r else None}
    if not fin:
        out.update(sales_yoy=yoy(cf, "revenue"), op_yoy=yoy(cf, "operating_income"),
                   np_yoy=yoy(cf, "net_income"), op_margin=_margin(cf, "operating_income"),
                   net_margin=_margin(cf, "net_income"), de=an.debt_to_equity(cf).value)
    out = {k: round(float(v), 2) for k, v in out.items() if v is not None}
    return dict(out, financial=fin) if out else None


def describe(f: dict | None) -> str:
    """One plain line of company numbers."""
    if not f:
        return "No company numbers in the weekly cache"
    bits = [("ROE", "roe", "{:.0f}%"), ("Sales", "sales_yoy", "{:+.0f}%"),
            ("Operating profit", "op_yoy", "{:+.0f}%"), ("Net profit", "np_yoy", "{:+.0f}%"),
            ("Operating margin", "op_margin", "{:.0f}%"), ("Debt/Equity", "de", "{:.1f}"),
            ("P/E", "pe", "{:.0f}"), ("P/B", "pb", "{:.1f}")]
    line = " · ".join(f"{lab} {fmt.format(f[k])}" for lab, k, fmt in bits if f.get(k) is not None)
    return ("Bank / NBFC / insurer: " if f.get("financial") else "") + (line or "no usable numbers")


def quality_check(f: dict | None, rules: dict = QUALITY) -> tuple[bool, str]:
    """(passes, plain reason) for the Quality momentum book."""
    if not f:
        return False, "no company numbers yet"
    def ge(k, lo, label):
        v = f.get(k)
        return (v is not None and v >= lo), f"{label} {'n/a' if v is None else f'{v:.0f}%'} (need {lo:.0f}%+)"
    if f.get("financial"):
        pb = f.get("pb")
        checks = [ge("roe", rules["fin_roe_min"], "ROE"),
                  (pb is not None and 0 < pb <= rules["fin_pb_max"],
                   f"P/B {'n/a' if pb is None else f'{pb:.1f}'} (need {rules['fin_pb_max']:.0f} or less)")]
    else:
        checks = [ge("roe", rules["roe_min"], "ROE"), ge("sales_yoy", rules["sales_growth_min"], "sales growth"),
                  ge("op_yoy", rules["op_growth_min"], "operating profit growth")]
    return all(ok for ok, _ in checks), ", ".join(t for _, t in checks)
