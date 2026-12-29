"""The VM's written reports are copied into the database, which is what gets backed up off the VM."""
import trade_store
from scripts.save_report_copy import save
from utils import kv


def test_report_files_are_saved_and_missing_ones_skipped(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(trade_store, "_SQLITE_PATH", str(tmp_path / "t.db"))
    report = tmp_path / "2026-12-30.md"
    report.write_text("day report ₹", encoding="utf-8")
    memory = tmp_path / "memory.md"
    memory.write_text("facts", encoding="utf-8")

    assert save([str(report), str(memory), str(tmp_path / "none.md")], "2026-12-30") == 2
    assert kv.read_strict("vm_report:2026-12-30.md", user_id="_system") == "day report ₹"
    assert kv.read_strict("vm_report:2026-12-30-memory.md", user_id="_system") == "facts"
