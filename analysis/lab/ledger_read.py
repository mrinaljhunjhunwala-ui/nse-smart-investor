"""Read the Lab app's call ledger from the main app, without switching this process to Lab storage.

The Lab keeps its own tables (Postgres schema ``lab`` / ``lab_<file>.db``). Read-only, and an empty
frame on any failure, so a main-app page never breaks because the Lab is unreachable.
"""
from __future__ import annotations

import logging
import os

import pandas as pd

import trade_store as _store
from analysis.verdict_ledger import TW_BUCKET_PREFIX

_log = logging.getLogger(__name__)

CALLS_SOURCE = "lab_top_picks"
WATCHLIST_SOURCE = "lab_tomorrow_watchlist"
_SQL = ("SELECT v.id, v.logged_date, v.logged_at, v.ticker, v.verdict, v.source, "
        "r.ret_5d, r.ret_20d, r.ret_60d, r.ret_250d, t.tag "
        "FROM {lab}verdict_log v "
        "LEFT JOIN {lab}verdict_forward_returns r ON r.verdict_log_id = v.id "
        "LEFT JOIN {lab}verdict_signal_tags t ON t.verdict_log_id = v.id AND t.tag LIKE ? "
        "WHERE v.source IN (?, ?) ORDER BY v.logged_at")


def _read(sql_params: tuple) -> pd.DataFrame:
    if _store._is_pg():
        with _store._get_conn() as conn:
            try:
                return _store.read_sql_df(_SQL.format(lab="lab.").replace("?", "%s"), conn, params=sql_params)
            finally:
                conn.rollback()   # leave no open transaction on the pooled connection
    import sqlite3
    folder, name = os.path.split(_store._SQLITE_PATH)
    path = os.path.abspath(os.path.join(folder, name if name.startswith("lab_") else "lab_" + name))
    if not os.path.exists(path):
        return pd.DataFrame()
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return _store.read_sql_df(_SQL.format(lab=""), conn, params=sql_params)
    finally:
        conn.close()


def lab_ledger(main_ledger: pd.DataFrame) -> pd.DataFrame:
    """The Lab's calls and watchlist picks, with a `bucket` column and the main app's average-stock
    returns for the same days, so both apps share one yardstick."""
    try:
        df = _read((TW_BUCKET_PREFIX + "%", CALLS_SOURCE, WATCHLIST_SOURCE))
    except Exception as e:                                  # noqa: BLE001
        _log.warning("lab ledger read failed: %s: %s", type(e).__name__, e)
        return pd.DataFrame()
    if df.empty:
        return df
    df = df.assign(bucket=df.pop("tag").str.removeprefix(TW_BUCKET_PREFIX))
    ew = [c for c in (main_ledger.columns if main_ledger is not None else []) if c.startswith("ew_ret_")]
    if ew:
        per_day = main_ledger.assign(logged_date=main_ledger["logged_date"].astype(str)).groupby("logged_date")[ew]
        df = df.join(per_day.first(), on=df["logged_date"].astype(str).rename("day"))
    return df
