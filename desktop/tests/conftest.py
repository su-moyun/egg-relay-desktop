"""Pytest configuration for the Egg Relay desktop core tests."""

from __future__ import annotations

import sys
from pathlib import Path

DESKTOP_DIR = Path(__file__).resolve().parent.parent
SRC_DIR = DESKTOP_DIR / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
