"""scripts/save_report_copy.py — keep a copy of the VM's written reports in the database.

The day reports, the Claude analyses, memory.md and the weekly reviews are files on the VM's own disk.
The database is dumped every night and copied off the VM (.github/workflows/db-backup.yml), so saving
their text there is what protects them if the VM is lost. Missing files are skipped.

Usage:  python scripts/save_report_copy.py FILE [FILE ...]
Restore: read the user_kv rows with user_id "_system" and k "vm_report:<file name>".
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from utils import kv  # noqa: E402


def save(paths: list, day: str = "") -> int:
    """Save each existing file's text under "vm_report:<name>"; returns how many were saved.
    `day` is added to the key of a file that is rewritten in place (memory.md), so old copies stay."""
    n = 0
    for path in paths:
        if not os.path.isfile(path):
            continue
        with open(path, encoding="utf-8", errors="replace") as f:
            text = f.read()
        name = os.path.basename(path)
        if day and name == "memory.md":
            name = f"{day}-{name}"
        kv.update(f"vm_report:{name}", lambda _, t=text: t, user_id="_system")
        n += 1
    return n


if __name__ == "__main__":
    import datetime as _dt
    today = _dt.datetime.now(_dt.timezone(_dt.timedelta(hours=5, minutes=30))).date().isoformat()
    print(f"saved {save(sys.argv[1:], today)} report file(s) to the database")
