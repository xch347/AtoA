"""Bundled resources and persistent files have different roots in onefile builds."""
import sys
from pathlib import Path

FROZEN = bool(getattr(sys, "frozen", False))
BUNDLE_ROOT = Path(sys._MEIPASS) if FROZEN else Path(__file__).resolve().parents[1]
APP_ROOT = Path(sys.executable).resolve().parent if FROZEN else Path(__file__).resolve().parents[1]
DATA_DIR = APP_ROOT / "data"
FRONTEND_DIR = BUNDLE_ROOT / "frontend"
ADAPTER_ASSETS_DIR = BUNDLE_ROOT / "backend" / "adapters"
ENV_FILE = APP_ROOT / ".env"
LOG_DIR = APP_ROOT / "logs"
