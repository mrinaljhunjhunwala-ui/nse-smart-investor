"""utils/portfolios.py — the owner's named portfolios (no Streamlit).

kv `portfolios` (user default) = {"Mrinal's Holdings": [rows], "Papa": [rows]}, row =
{"ticker": "X.NS", "quantity": float, "avg_buy_price": float, "date_bought": "YYYY-MM-DD" or ""}.
"Mrinal's Holdings" mirrors the Angel One broker account (the alerts job syncs it daily) and is short
term; "Papa" is entered by hand, never touched by the sync, and long term (dividends plus growth). The
older single list `manual_portfolio_holdings` is read once as the broker portfolio when that entry is
missing, and kept as a mirror of it for older readers. An entry saved as "Angel One" is renamed.
"""
from __future__ import annotations

from typing import Dict, List, Optional

KEY = "portfolios"
LEGACY_KEY = "manual_portfolio_holdings"
BROKER = "Mrinal's Holdings"
OLD_BROKER_NAMES = ("Angel One",)
NAMES = (BROKER, "Papa")
LONG_TERM = frozenset({"Papa"})       # no trailing line, no sell pressure from a low momentum score


def _renamed(d: dict) -> dict:
    for old in OLD_BROKER_NAMES:
        if old in d:
            rows = d.pop(old)
            d.setdefault(BROKER, rows)
    return d


def is_long_term(names) -> bool:
    """True when every portfolio holding the stock is a long-term one."""
    names = list(names or [])
    return bool(names) and all(n in LONG_TERM for n in names)


def _store():
    import trade_store as store
    return store


def _strict():
    """trade_store's read that raises on failure; the live app may still run a trade_store without it."""
    from utils import kv
    return getattr(_store(), "kv_get_strict", None) or kv.read_strict


def base(t) -> str:
    return str(t or "").upper().replace(".NS", "").replace(".BO", "").strip()


def load(strict: bool = False) -> Dict[str, List[dict]]:
    """Every portfolio by name. Unreadable: empty lists, or raises when `strict` (anything that
    edits and saves the rows must be strict, or a database hiccup reads as "no holdings")."""
    try:
        get = _strict() if strict else _store().kv_get
        raw = get(KEY, None)
        out = {k: list(v) for k, v in raw.items() if isinstance(v, list)} if isinstance(raw, dict) else {}
        _renamed(out)
        if BROKER not in out:
            legacy = get(LEGACY_KEY, None)
            if isinstance(legacy, list):
                out[BROKER] = list(legacy)
    except Exception:                                       # noqa: BLE001
        if strict:
            raise
        out = {}
    for n in NAMES:
        out.setdefault(n, [])
    return out


def save(name: str, rows: List[dict]) -> bool:
    """Replace one portfolio's rows; the others are re-read and kept as they are.
    Raises, saving nothing, when that read fails: the others would be wiped."""
    store = _store()
    raw = _strict()(KEY, None)
    cur = _renamed(dict(raw)) if isinstance(raw, dict) else {}
    if BROKER not in cur and name != BROKER:              # migrate the old list before writing
        legacy = _strict()(LEGACY_KEY, None)
        if isinstance(legacy, list):
            cur[BROKER] = legacy
    cur[name] = list(rows)
    ok = bool(store.kv_set(KEY, cur))
    if ok and name == BROKER:
        store.kv_set(LEGACY_KEY, list(rows))
    return ok


def all_rows(pf: Optional[Dict[str, List[dict]]] = None) -> List[dict]:
    """Every row of every portfolio, each with a "portfolio" field added."""
    pf = load() if pf is None else pf
    return [{**r, "portfolio": n} for n, rows in pf.items() for r in rows if isinstance(r, dict)]


def where_held(pf: Optional[Dict[str, List[dict]]] = None) -> Dict[str, List[str]]:
    """{bare symbol: [portfolio names]} in portfolio order."""
    out: Dict[str, List[str]] = {}
    for r in all_rows(pf):
        s = base(r.get("ticker"))
        if s and r["portfolio"] not in out.setdefault(s, []):
            out[s].append(r["portfolio"])
    return out


def mirror_broker(rows: List[dict], broker: List[dict]) -> tuple:
    """New broker-portfolio rows from broker holdings (symbol / qty / avg_price): broker quantity and
    average price win, a known date_bought is kept, rows the broker no longer holds are dropped.
    Returns (rows, added, removed, changed) symbol lists."""
    old = {base(r.get("ticker")): r for r in rows if isinstance(r, dict)}
    new, added, changed = [], [], []
    for h in broker:
        s, qty = base(h.get("symbol")), float(h.get("qty") or 0)
        if not s or qty <= 0 or any(base(r["ticker"]) == s for r in new):
            continue
        row = {"ticker": f"{s}.NS", "quantity": qty, "avg_buy_price": float(h.get("avg_price") or 0),
               "date_bought": (old.get(s) or {}).get("date_bought", "")}
        if s not in old:
            added.append(s)
        elif (float(old[s].get("quantity") or 0), float(old[s].get("avg_buy_price") or 0)) != \
                (row["quantity"], row["avg_buy_price"]):
            changed.append(s)
        new.append(row)
    removed = [s for s in old if s and s not in {base(r["ticker"]) for r in new}]
    return new, added, removed, changed


def parse_rows(text: str) -> tuple:
    """Rows from pasted / CSV text, one stock a line: ticker, quantity, average price. A header line
    and blank lines are skipped. Returns (rows, bad_lines)."""
    rows, bad = [], []
    for line in str(text or "").splitlines():
        parts = [p.strip() for p in line.replace("\t", ",").split(",")]
        if not any(parts):
            continue
        try:
            sym, qty, avg = base(parts[0]), float(parts[1]), float(parts[2].replace("₹", ""))
        except (IndexError, ValueError):
            if rows or bad or not parts[0].isalpha() or base(parts[0]) not in ("TICKER", "SYMBOL", "STOCK"):
                bad.append(line.strip())
            continue
        if not sym or qty <= 0 or avg <= 0:
            bad.append(line.strip())
            continue
        rows.append({"ticker": f"{sym}.NS", "quantity": qty, "avg_buy_price": avg, "date_bought": ""})
    return rows, bad


# ── Undo (My Portfolio) ──────────────────────────────────────────────────────
UNDO_KEY = "portfolios_undo"   # {portfolio name: [{"at": iso time, "rows": [...]}, ...]}, newest last
UNDO_STEPS = 10


def _undo_all() -> dict:
    d = _strict()(UNDO_KEY, None)
    return dict(d) if isinstance(d, dict) else {}


def remember(name: str, rows: List[dict], at: str) -> None:
    """Keep `rows` (the list as it was before a change) so the change can be undone."""
    d = _undo_all()
    d[name] = (d.get(name) or [])[-(UNDO_STEPS - 1):] + [{"at": at, "rows": list(rows)}]
    _store().kv_set(UNDO_KEY, d)


def last_undo(name: str) -> Optional[dict]:
    """The newest saved step, or None (also when it can't be read)."""
    try:
        steps = _undo_all().get(name) or []
    except Exception:                                       # noqa: BLE001
        return None
    return steps[-1] if steps else None


def undo(name: str) -> bool:
    """Put the list back as it was before the last change. False when nothing was saved."""
    d = _undo_all()
    steps = list(d.get(name) or [])
    if not steps or not save(name, steps[-1]["rows"]):
        return False
    d[name] = steps[:-1]
    _store().kv_set(UNDO_KEY, d)
    return True


def undo_preview(now_rows: List[dict], old_rows: List[dict]) -> str:
    """What undoing would do, in plain words."""
    now = {base(r.get("ticker")): r for r in now_rows if isinstance(r, dict)}
    old = {base(r.get("ticker")): r for r in old_rows if isinstance(r, dict)}
    fields = ("quantity", "avg_buy_price", "date_bought")
    parts = []
    for label, syms in (("bring back", [s for s in old if s not in now]),
                        ("remove", [s for s in now if s not in old]),
                        ("put back the old numbers for",
                         [s for s in old if s in now and any(old[s].get(f) != now[s].get(f) for f in fields)])):
        if syms:
            parts.append(f"{label} {', '.join(syms)}")
    return "; ".join(parts)
