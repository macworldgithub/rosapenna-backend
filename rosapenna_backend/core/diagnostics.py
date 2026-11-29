"""Paths for local automation diagnostics."""

import os
from pathlib import Path

TEMP_DIR = Path(os.environ.get("BOOKING_DIAGNOSTICS_DIR") or Path(__file__).resolve().parents[2] / ".temp")


def temp_output_path(filename: str) -> Path:
    TEMP_DIR.mkdir(parents=True, exist_ok=True)
    return TEMP_DIR / filename
