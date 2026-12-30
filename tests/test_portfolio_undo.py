"""My Portfolio's undo."""
from utils import portfolios


def test_undo_brings_back_a_deleted_stock(tmp_path, monkeypatch):
    import trade_store
    saved: dict = {}
    monkeypatch.setattr(trade_store, "kv_set", lambda k, v, *a, **kw: saved.__setitem__(k, v) or True)
    monkeypatch.setattr(trade_store, "kv_get_strict",
                        lambda k, default=None, *a, **kw: saved.get(k, default), raising=False)
    old = [{"ticker": "A.NS", "quantity": 5.0, "avg_buy_price": 10.0, "date_bought": ""}]
    portfolios.save("Papa", old)
    portfolios.remember("Papa", old, "2026-12-29T10:00:00+05:30")
    portfolios.save("Papa", [])
    assert portfolios.undo_preview([], old) == "bring back A"
    assert portfolios.undo("Papa")
    assert saved[portfolios.KEY]["Papa"] == old
    assert portfolios.last_undo("Papa") is None
