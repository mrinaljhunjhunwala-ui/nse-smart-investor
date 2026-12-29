"""utils/kv.py — safe read-then-write on trade_store's settings table (no Streamlit).

Not in trade_store: the live apps keep the trade_store they started with until they restart, while
utils/ is loaded again after every deploy (dashboard/shared/fresh_code.py). So this file may only use
trade_store names that have been there for long: _kv_ensure, _get_conn, _is_pg, _q.
"""
from __future__ import annotations

import json
from typing import Any, Callable

_SELECT = "SELECT v FROM user_kv WHERE user_id=? AND k=?"


def read_strict(key: str, default: Any = None, user_id: str = "default") -> Any:
    """The saved value, or `default` when nothing is saved. Raises when the read fails."""
    import trade_store as store
    store._kv_ensure()
    with store._get_conn() as conn:
        cur = conn.cursor()
        cur.execute(store._q(_SELECT), (user_id, key))
        row = cur.fetchone()
        return json.loads(row[0]) if row and row[0] is not None else default


def update(key: str, fn: Callable[[Any], Any], default: Any = None, user_id: str = "default") -> Any:
    """Read a setting, pass it to `fn` and save what `fn` returns, as one step: a change another process
    makes meanwhile waits its turn instead of being overwritten. Returns the saved value; raises when it
    could not be saved. `fn` must be quick and must not touch the store."""
    import trade_store as store
    store._kv_ensure()
    with store._get_conn() as conn:
        cur = conn.cursor()
        try:
            if store._is_pg():   # a row lock can't guard a key that does not exist yet
                cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"{user_id}:{key}",))
            else:
                cur.execute("BEGIN IMMEDIATE")
            cur.execute(store._q(_SELECT), (user_id, key))
            row = cur.fetchone()
            value = fn(json.loads(row[0]) if row and row[0] is not None else default)
            cur.execute(store._q("INSERT INTO user_kv (user_id, k, v) VALUES (?, ?, ?) "
                                 "ON CONFLICT (user_id, k) DO UPDATE SET v = EXCLUDED.v"),
                        (user_id, key, json.dumps(value)))
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    return value
