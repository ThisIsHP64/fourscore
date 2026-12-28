from __future__ import annotations

import stat
from pathlib import Path

import pytest

from fourscore_tools import cli, desktop, launch


def _script(tmp_path: Path) -> Path:
    script = tmp_path / "fourscore"
    script.write_text("#!/bin/sh\n")
    script.chmod(0o755)
    return script


def _keys(text: str) -> dict[str, str]:
    lines = text.splitlines()
    assert lines[0] == "[Desktop Entry]"
    return dict(line.split("=", 1) for line in lines[1:] if line)


def test_desktop_entry_runs_script_with_args(tmp_path: Path) -> None:
    keys = _keys(desktop.desktop_entry(Path("/opt/fs/fourscore"), Path("/opt/fs/icon.png"),
                                       ["--renderer", "vulkan", "--notify"]))
    assert keys["Exec"] == "/opt/fs/fourscore --renderer vulkan --notify"
    assert keys["Icon"] == "/opt/fs/icon.png"
    assert keys["Terminal"] == "false" and keys["Type"] == "Application"
    assert keys["StartupWMClass"] == launch.APP_ID


@pytest.mark.parametrize("arg,quoted", [
    ("/home/me/My Phone/fourscore", '"/home/me/My Phone/fourscore"'),
    ("100%", "100%%"),
    ('a"b', '"a\\\\"b"'),
    ("$HOME", '"\\\\$HOME"'),
    ("", '""'),
])
def test_exec_arg_follows_the_spec(arg: str, quoted: str) -> None:
    assert desktop._exec_arg(arg) == quoted


def test_desktop_entry_refuses_line_breaks() -> None:
    with pytest.raises(desktop.DesktopError):
        desktop.desktop_entry(Path("/a"), Path("/b"), ["x\nExec=evil"])
    with pytest.raises(desktop.DesktopError):
        desktop.desktop_entry(Path("/a"), Path("/b\nX=y"), [])


def test_install_and_uninstall(tmp_path: Path) -> None:
    apps = tmp_path / "apps"
    icon = tmp_path / "icon.png"
    icon.write_bytes(b"png")
    path = desktop.install(["--renderer", "vulkan"], apps, _script(tmp_path), icon)
    assert path == apps / desktop.DESKTOP_FILE_NAME
    assert stat.S_IMODE(path.stat().st_mode) == 0o644
    assert _keys(path.read_text())["Exec"].endswith("fourscore --renderer vulkan")
    assert not list(apps.glob("*.partial"))
    assert desktop.uninstall(apps) == path and not path.exists()
    assert desktop.uninstall(apps) is None


def _old_entry(tmp_path: Path, options: str) -> tuple[Path, Path, Path]:
    """an entry as it was written while there was only the iPhone 4, spelled out in full."""
    script, icon, apps = _script(tmp_path), tmp_path / "icon.png", tmp_path / "apps"
    icon.write_bytes(b"png")
    apps.mkdir()
    (apps / desktop.DESKTOP_FILE_NAME).write_text(
        "[Desktop Entry]\nType=Application\nVersion=1.0\nName=Fourscore\nGenericName=iPhone 4 Emulator\n"
        f"Comment=Boot the emulated iPhone 4 with its saved state\nExec={script} {options}--notify\nIcon={icon}\n"
        "Terminal=false\nCategories=Game;Emulator;\nStartupNotify=false\nStartupWMClass=fourscore\n")
    return apps, script, icon


@pytest.mark.parametrize("options", ["", "--renderer vulkan "])
def test_an_entry_from_the_one_phone_days_is_updated_once(tmp_path: Path, options: str) -> None:
    apps, script, icon = _old_entry(tmp_path, options)
    assert desktop.upgrade_old_entry(apps, script, icon)
    keys = _keys((apps / desktop.DESKTOP_FILE_NAME).read_text())
    assert keys["GenericName"] == desktop.GENERIC_NAME and keys["Comment"] == desktop.COMMENT
    assert keys["Exec"] == f"{script} --notify"
    assert not desktop.upgrade_old_entry(apps, script, icon)


def test_an_old_entry_with_options_of_its_own_is_left_alone(tmp_path: Path) -> None:
    apps, script, icon = _old_entry(tmp_path, "--skin white ")
    before = (apps / desktop.DESKTOP_FILE_NAME).read_text()
    assert not desktop.upgrade_old_entry(apps, script, icon)
    assert (apps / desktop.DESKTOP_FILE_NAME).read_text() == before


def test_install_refuses_missing_pieces(tmp_path: Path) -> None:
    with pytest.raises(desktop.DesktopError, match="script"):
        desktop.install([], tmp_path, tmp_path / "nope", tmp_path / "icon.png")
    with pytest.raises(desktop.DesktopError, match="icon"):
        desktop.install([], tmp_path, _script(tmp_path), tmp_path / "icon.png")


def test_applications_dir_follows_xdg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    assert desktop.applications_dir() == tmp_path / "applications"


def test_shipped_launcher_pieces_exist() -> None:
    assert desktop.ICON.is_file() and desktop.LAUNCHER_SCRIPT.is_file()


def test_cli_install_launcher(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    entry = tmp_path / "applications" / desktop.DESKTOP_FILE_NAME
    assert cli.main(["install-launcher"]) == 0
    assert _keys(entry.read_text())["Exec"].endswith("fourscore --notify")
    assert cli.main(["install-launcher", "--", "--skin", "white"]) == 0
    assert _keys(entry.read_text())["Exec"].endswith("fourscore --skin white --notify")
    # a typo is refused at install time and leaves the working entry alone
    assert cli.main(["install-launcher", "--", "--skin", "pink"]) == 1
    assert "--skin white" in entry.read_text()
    assert cli.main(["install-launcher", "--uninstall"]) == 0 and not entry.exists()
