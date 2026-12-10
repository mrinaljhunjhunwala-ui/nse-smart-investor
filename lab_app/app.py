"""lab_app/app.py — entry for the separate experimental "NSE Lab" Streamlit app.

Deploy as a second Streamlit Cloud app with main file path ``lab_app/app.py``
(see lab_app/DEPLOY.md). Only five pages; its records live apart from the main
app (lab_app/common.enable_lab_storage).
"""
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import streamlit as st  # noqa: E402

from lab_app.common import PAGES, enable_lab_storage  # noqa: E402

enable_lab_storage()   # before any page touches storage
st.set_page_config(page_title="NSE Lab", page_icon="🧪", layout="wide",
                   initial_sidebar_state="expanded")
# position="hidden": the repo config hides sidebar nav; common.boot() draws the links.
st.navigation([st.Page(os.path.join(_ROOT, "lab_app", p), title=t, icon=i, default=(n == 0))
               for n, (p, t, i) in enumerate(PAGES)], position="hidden").run()
