"""A paper buy happens only at a price the stock traded after the order (PGIL, 29 Dec 2026)."""
import datetime as dt

import pandas as pd
import pytest

import trade_store as store
from trading import limit_orders as lo

ACCT = "LimitUT"
MON = dt.date(2026, 11, 30)


def at(h, m, day=MON):
    return dt.datetime.combine(day, dt.time(h, m))


def quote(price, when):
    return lambda t: {"price": price, "as_of": when.isoformat()}


def bars(rows, day=MON):
    return pd.DataFrame([{"Open": o, "Low": low} for _, _, o, low in rows],
                        index=[at(h, m, day) for h, m, _, _ in rows])


def levels(p):
    return round(p * 0.92, 2), None


def submit(limit, now, price, **kw):
    return lo.submit("PGIL.NS", 10, ACCT, limit, levels, now=now, quote_fn=quote(price, now), **kw)


@pytest.fixture(autouse=True)
def clean():
    for key in (lo.ORDERS_KEY, lo.LAPSED_KEY):
        store.kv_set(key, [], user_id=lo.KV_USER)
    store.delete_account(ACCT)


def trades():
    df = store.load_by_account(ACCT)
    return [] if df.empty else df.to_dict("records")


def test_price_above_the_typed_price_waits_and_earlier_dips_dont_count():
    before = len(trades())
    r = submit(1770.40, at(10, 0), 1795.0)
    assert r["status"] == "waiting" and len(trades()) == before
    # 09:45 was below the price, but before the order; nothing after it is
    b = bars([(9, 45, 1760, 1755), (10, 1, 1795, 1790)])
    assert lo.process(now=at(10, 5), bars_fn=lambda t: b)["pending"] == 1 and len(trades()) == before
    # it comes down later: filled at the typed price, stamped at that minute
    b = bars([(9, 45, 1760, 1755), (10, 1, 1795, 1790), (11, 0, 1775, 1768)])
    assert lo.process(now=at(11, 5), bars_fn=lambda t: b)["filled"] == 1
    t = trades()[-1]
    assert t["price"] == 1770.40 and str(t["timestamp"]).startswith("2026-11-30T11:00")
    assert lo.pending() == [] and lo.process(now=at(11, 6), bars_fn=lambda t: b)["filled"] == 0


def test_never_reached_is_dropped_after_the_close():
    before = len(trades())
    submit(1700.0, at(10, 0), 1795.0)
    b = bars([(10, 1, 1795, 1750)])
    assert lo.process(now=at(16, 30), bars_fn=lambda t: b)["lapsed"] == 1
    assert len(trades()) == before and "never came down" in lo.lapsed(ACCT)[0]["why"]


def test_price_already_at_or_below_buys_now_at_the_live_price():
    r = submit(1800.0, at(10, 0), 1795.0)
    assert r == {"status": "filled", "id": r["id"], "price": 1795.0}
    assert submit(None, at(10, 0), 1796.0)["price"] == 1796.0


def test_old_quote_or_shut_market_does_not_buy():
    before = len(trades())
    old = quote(1795.0, at(9, 30))
    r = lo.submit("PGIL.NS", 10, ACCT, None, levels, now=at(10, 0), quote_fn=old)
    assert r["status"] == "waiting" and r["day"] == MON and r["price"] == round(1795 * 1.005, 2)
    r = submit(1770.40, at(20, 0), 1776.9)
    assert r["status"] == "waiting" and r["day"] == dt.date(2026, 12, 1)
    assert len(trades()) == before
    # next morning it opens below the price: bought at the open
    b = bars([(9, 15, 1750, 1745)], day=dt.date(2026, 12, 1))
    lo.process(now=at(9, 20, dt.date(2026, 12, 1)), bars_fn=lambda t: b)
    assert trades()[-1]["price"] == 1750


def test_cancel_and_unreachable_prices_keep_the_order():
    submit(1700.0, at(10, 0), 1795.0)

    def boom(t):
        raise OSError("blocked")
    assert lo.process(now=at(11, 0), bars_fn=boom)["pending"] == 1
    lo.cancel(lo.pending(ACCT)[0]["id"])
    assert lo.pending() == []
