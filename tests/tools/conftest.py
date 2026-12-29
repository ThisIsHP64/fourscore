from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))

FIRMWARE = ROOT / "firmware"
IPSW = FIRMWARE / "iPhone3,1_5.1.1_9B208_Restore.ipsw"
KEYS = FIRMWARE / "keys" / "iPhone3,1_9B208.json"
# the data home override the session started with, before isolated_data_home replaces it per test
ORIGINAL_HOME_ENV = os.environ.get("FOURSCORE_HOME")


@pytest.fixture
def real_firmware() -> tuple[Path, Path]:
    # firmware is user supplied and never committed, so these tests only run locally
    if not IPSW.is_file() or not KEYS.is_file():
        pytest.skip("ipsw or key file not present in firmware/")
    return IPSW, KEYS


@pytest.fixture(autouse=True)
def isolated_data_home(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Path:
    """keeps every test away from the user's real phone, such as its saved location."""
    home = tmp_path_factory.mktemp("data-home")
    monkeypatch.setenv("FOURSCORE_HOME", str(home))
    return home


@pytest.fixture(autouse=True)
def no_launcher_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """runs boot straight away in tests, and leave the user's real app menu entry alone; launcher tests
    patch these back in themselves."""
    from fourscore_tools import cli

    monkeypatch.setattr(cli, "_shows_launcher", lambda args: False)
    monkeypatch.setattr(cli, "_upgrade_app_menu_entry", lambda: None)


@pytest.fixture(autouse=True)
def no_window_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    """fails a test that would leave a real setup or launcher window waiting for someone to use it."""
    from fourscore_tools import ios5

    def refuse(app: ios5.App) -> None:
        app.close()
        # pytest.fail is not an Exception, so the code under test cannot catch it
        pytest.fail("a test opened a real window")

    monkeypatch.setattr(ios5.App, "run", refuse)
