"""where the built phone lives on the host.

setup writes the boot bundle and base nand image here and run reads them back, so
both agree without the user passing paths. FOURSCORE_HOME moves everything, which
also lets a checkout keep several phones side by side.
"""
from __future__ import annotations

import os
from pathlib import Path

HOME_ENV = "FOURSCORE_HOME"
BUNDLE_NAME = "boot.fsb"
BASE_IMAGE_NAME = "nand-base.img"
STATE_DIR_NAME = "state"
SETUP_RECORD_NAME = "setup.json"


def data_home() -> Path:
    """FOURSCORE_HOME, else the xdg data directory's fourscore folder."""
    override = os.environ.get(HOME_ENV)
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_DATA_HOME")
    # the xdg spec says relative values are invalid and must be ignored
    base = Path(xdg) if xdg and os.path.isabs(xdg) else Path.home() / ".local" / "share"
    return base / "fourscore"


def bundle_path() -> Path:
    return data_home() / BUNDLE_NAME


def base_image_path() -> Path:
    return data_home() / BASE_IMAGE_NAME


def state_dir() -> Path:
    return data_home() / STATE_DIR_NAME


def setup_record_path() -> Path:
    return data_home() / SETUP_RECORD_NAME
