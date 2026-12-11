"""scripts/lab_fundamentals.py — weekly refresh of a few company numbers for the lab books
(Oracle VM job nse-job-lab-fundamentals.timer, Saturday 06:00 IST).

Screener.in only, at most one page every 3 s (about an hour for the ~1,050 lab stocks), into
lab kv analysis.lab.fundamentals.FUND_KEY = {"as_of": date, "rows": {ticker: numbers}}. A stock
that fails keeps last week's numbers. Ten empty pages in a row means Screener is refusing us:
stop and keep what we have. Progress is saved every 100 stocks. scripts/lab_daily.py reads it.
"""
from __future__ import annotations

import logging
import os
import sys
from typing import Optional

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

_log = logging.getLogger("lab_fundamentals")

KV_USER = "_system"
GAP_S = 3.0          # seconds between Screener requests (its own throttle is 1.2 s)
MAX_EMPTY_RUN = 10
SAVE_EVERY = 100


def _screener_service():
    from analysis.fundamentals.providers import screener_fundamentals as sf
    from analysis.fundamentals.service import FundamentalsService
    sf._MIN_INTERVAL_S = max(sf._MIN_INTERVAL_S, GAP_S)
    return FundamentalsService(providers=[sf.ScreenerFundamentalProvider()])


def run(tickers: Optional[list] = None, service=None, today=None) -> dict:
    from lab_app import common as c
    c.enable_lab_storage()
    import trade_store as store
    from analysis.lab import fundamentals as fund
    from data.universe import get_sector, get_universe
    service = service or _screener_service()
    tickers = tickers if tickers is not None else get_universe(c.UNIVERSE)
    day = (today or c.today_ist()).isoformat()
    rows = dict((store.kv_get(fund.FUND_KEY, {}, user_id=KV_USER) or {}).get("rows") or {})

    def save():
        if not store.kv_set(fund.FUND_KEY, {"as_of": day, "rows": rows}, user_id=KV_USER, compact=True):
            _log.error("lab fundamentals not saved")

    updated = empty_run = tried = 0
    for tried, t in enumerate(tickers, 1):
        try:
            snap = fund.snapshot(service.get_fundamentals(t), get_sector(t))
        except Exception as e:
            _log.info("%s: %s", t, e)
            snap = None
        if snap:
            rows[t] = dict(snap, as_of=day)
            updated += 1
            empty_run = 0
        else:
            empty_run += 1
            if empty_run >= MAX_EMPTY_RUN:
                _log.warning("%d empty pages in a row: Screener may be refusing us, stopping", empty_run)
                break
        if tried % SAVE_EVERY == 0:
            save()
    save()
    return {"tried": tried, "updated": updated, "stored": len(rows), "stopped_early": empty_run >= MAX_EMPTY_RUN}


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    print(run())
    return 0


if __name__ == "__main__":
    sys.exit(main())
