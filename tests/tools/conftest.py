from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))

FIRMWARE = ROOT / "firmware"
IPSW = FIRMWARE / "iPhone3,1_5.1.1_9B208_Restore.ipsw"
KEYS = FIRMWARE / "keys" / "iPhone3,1_9B208.json"


@pytest.fixture
def real_firmware() -> tuple[Path, Path]:
    # firmware is user supplied and never committed, so these tests only run locally
    if not IPSW.is_file() or not KEYS.is_file():
        pytest.skip("ipsw or key file not present in firmware/")
    return IPSW, KEYS
