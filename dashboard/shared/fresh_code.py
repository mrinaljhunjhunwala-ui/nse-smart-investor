"""dashboard/shared/fresh_code.py - load new shared code after a deploy, without a reboot.

Streamlit Cloud pulls each merge to main into the running app, and page files are
re-executed every run, but modules outside the main script's folder (analysis/,
trading/, data/, lab_app's analysis/lab/ ...) stay in sys.modules as the old copy
until the process restarts. Since the hourly keep-awake (16 Dec 2026) the apps never
restart, so a merge to those folders never went live.

refresh_if_deployed() reads the checked-out git commit (two tiny file reads). When it
differs from the one this process last saw, it drops the repo's own modules from
sys.modules and clears Streamlit's caches; the caller then reruns so every import
loads the new code. trade_store is left alone: it holds the database pool and the
Lab's storage patch (lab_app.common.enable_lab_storage).
"""
from __future__ import annotations

import os
import sys
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
PACKAGES = ("alerts", "analysis", "backtest", "dashboard", "data", "lab_app", "models",
            "research", "strategies", "trading", "utils")

_lock = threading.Lock()
_seen: str | None = None


def _read(path: str) -> str:
    with open(path, encoding="utf-8") as f:
        return f.read().strip()


def _stamp() -> str | None:
    """The deployed version: git HEAD commit, else the newest .py mtime when there is no .git."""
    git = os.path.join(ROOT, ".git")
    if os.path.isfile(git):   # worktree: ".git" is a pointer file
        git = _read(git).split("gitdir:", 1)[1].strip()
    if not os.path.isdir(git):
        return str(max(os.path.getmtime(os.path.join(d, f))
                       for p in PACKAGES for d, _, fs in os.walk(os.path.join(ROOT, p))
                       for f in fs if f.endswith(".py")))
    head = _read(os.path.join(git, "HEAD"))
    if not head.startswith("ref:"):
        return head
    ref = head[4:].strip()
    common = os.path.join(git, "commondir")
    for d in (git, os.path.join(git, _read(common)) if os.path.isfile(common) else git):
        if os.path.isfile(os.path.join(d, ref)):
            return _read(os.path.join(d, ref))
        if os.path.isfile(os.path.join(d, "packed-refs")):
            for line in _read(os.path.join(d, "packed-refs")).splitlines():
                if line.endswith(" " + ref):
                    return line.split()[0]
    return None


def refresh_if_deployed() -> bool:
    """True when a new deploy was seen and the repo's modules were dropped: the caller
    should st.rerun(). The first call in a process only records the version. Never raises."""
    global _seen
    try:
        stamp = _stamp()
        if stamp is None or stamp == _seen:
            return False
        with _lock:
            if stamp == _seen:   # another session's run got here first
                return False
            first, _seen = _seen is None, stamp
            if first:
                return False
            for name in [n for n in list(sys.modules) if n.split(".")[0] in PACKAGES and n != __name__]:
                f = getattr(sys.modules.get(name), "__file__", None) or ""
                if os.path.abspath(f).startswith(ROOT + os.sep):
                    sys.modules.pop(name, None)
        import streamlit as st
        st.cache_data.clear()
        st.cache_resource.clear()
        return True
    except Exception:
        return False
