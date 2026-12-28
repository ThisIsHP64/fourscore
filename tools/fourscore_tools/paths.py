"""where the built phone lives on the host.

setup writes the boot bundle and base nand image here and run reads them back, so
both agree without the user passing paths. FOURSCORE_HOME moves everything, which
also lets a checkout keep several phones side by side.
"""
from __future__ import annotations

import os
from pathlib import Path

from .devices import DEFAULT_PHONE, DEVICES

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


def phone_home(phone: str = DEFAULT_PHONE, home: Path | None = None) -> Path:
    """where one phone's files live. the first phone stays at the top, where it was before there were two.

    the options, the location, and the web remote's settings are shared and stay in the data home."""
    if phone not in DEVICES:
        raise ValueError(f"unknown phone {phone!r}")
    home = home if home is not None else data_home()
    return home if phone == DEFAULT_PHONE else home / phone


def bundle_path(phone: str = DEFAULT_PHONE, home: Path | None = None) -> Path:
    return phone_home(phone, home) / BUNDLE_NAME


def base_image_path(phone: str = DEFAULT_PHONE, home: Path | None = None) -> Path:
    return phone_home(phone, home) / BASE_IMAGE_NAME


def state_dir(phone: str = DEFAULT_PHONE, home: Path | None = None) -> Path:
    return phone_home(phone, home) / STATE_DIR_NAME


def setup_record_path(phone: str = DEFAULT_PHONE, home: Path | None = None) -> Path:
    return phone_home(phone, home) / SETUP_RECORD_NAME


def is_built(phone: str = DEFAULT_PHONE, home: Path | None = None) -> bool:
    """whether setup has built this phone, so that it can start."""
    return bundle_path(phone, home).is_file() and base_image_path(phone, home).is_file()
