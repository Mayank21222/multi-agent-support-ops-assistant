"""Streamlit Community Cloud entry point.

Community Cloud installs ``requirements.txt`` and runs this file from the
repository root. The package lives under ``src/``, so add that directory to
``sys.path`` and execute the real console. Keeping this shim at the root also
avoids relying on ``pip install -e .``, which some cloud builders ignore.

Local runs can keep using::

    streamlit run src/support_ops/ui/streamlit_app.py
"""

from __future__ import annotations

import runpy
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))

runpy.run_path(str(ROOT / "src" / "support_ops" / "ui" / "streamlit_app.py"), run_name="__main__")
