import sqlite3

import trade_store


def test_daily_scores_upsert_keeps_latest(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(trade_store, "_database_url", lambda: None)
    db = tmp_path / "t.db"
    monkeypatch.setattr(trade_store, "_SQLITE_PATH", str(db))

    aaa = {"score": 50, "technical": 20, "momentum": 15, "volume": 10, "sentiment": 5,
           "action": "HOLD", "price": 100.0, "vix_regime": "normal"}
    assert trade_store.save_daily_scores({"AAA": aaa, "BBB": {"score": 40, "price": 10.0}},
                                         logged_date="2026-12-07") == 2
    trade_store.save_daily_scores({"AAA": {**aaa, "score": 70, "action": "BUY", "price": 105.0}},
                                  logged_date="2026-12-07")

    with sqlite3.connect(db) as conn:
        rows = conn.execute("SELECT ticker, score, action, close_price, regime "
                            "FROM daily_scores ORDER BY ticker").fetchall()
    assert rows == [("AAA", 70.0, "BUY", 105.0, "normal"), ("BBB", 40.0, None, 10.0, None)]
