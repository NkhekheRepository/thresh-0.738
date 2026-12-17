"""Portable path resolution for the bundled Alpha Command Center.

The original dashboard hardcoded ``C:\\Users\\Nkhekhe\\alpha_system``. In this
deploy bundle it lives at ``<repo>/deploy/live_bybit/web_dashboard`` so the
repo root is resolved relative to this file, with an optional override via the
``ALPHA_SYSTEM_ROOT`` environment variable.
"""
import os
from pathlib import Path

_HERE = Path(__file__).resolve().parent  # <repo>/deploy/live_bybit/web_dashboard
ROOT = Path(os.environ.get("ALPHA_SYSTEM_ROOT") or _HERE.parents[2]).resolve()
DRY_DATA = ROOT / "dry_data"
MODELS = ROOT / "models"
BYBIT_ENV = ROOT / "bybit_alpha4.env"
