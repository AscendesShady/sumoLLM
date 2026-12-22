"""Finds SUMO and puts its Python tools (traci, sumolib) on the path. Import it before them.

SUMO_HOME, which SUMO's installer sets, comes first; else the pip package eclipse-sumo, which sumoLLM.bat installs when
there is no SUMO on the computer."""

import os
import sys
from pathlib import Path

if not (Path(os.environ.get("SUMO_HOME") or "none") / "tools" / "traci").is_dir():
    os.environ.pop("SUMO_HOME", None)
    try:
        import sumo  # noqa: F401  (it sets SUMO_HOME)
    except ImportError:
        sys.exit("SUMO not found. Run sumoLLM.bat, which installs it, or: pip install eclipse-sumo==1.24.0")
sys.path.insert(1, str(Path(os.environ["SUMO_HOME"]) / "tools"))
