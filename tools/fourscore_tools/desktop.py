"""desktop launcher: an app menu entry that boots the phone without a terminal.

the entry follows the freedesktop desktop entry spec and lives in the user's own
applications directory, so installing it needs no root and touches nothing
system wide. it points at the repository's fourscore script by absolute path,
which means a moved checkout needs the launcher installed again.
"""
from __future__ import annotations

import os
from pathlib import Path

from . import launch

DESKTOP_FILE_NAME = f"{launch.APP_ID}.desktop"
LAUNCHER_SCRIPT = launch.ROOT / "fourscore"
ICON = launch.ROOT / "assets" / "icon.png"
# the launcher window picks and remembers the options, so the entry pins none
DEFAULT_RUN_ARGS: tuple[str, ...] = ()
# what entries pinned before the launcher existed; such an entry would override the saved renderer
OLD_DEFAULT_RUN_ARGS = ("--renderer", "vulkan")

GENERIC_NAME = "iPhone Emulator"
COMMENT = "TODO_COPY: app_menu_comment"

# characters the exec key reserves inside a quoted argument (spec section "the exec key")
_EXEC_ESCAPED = ('\\', '"', "`", "$")
# characters that force an exec argument into quotes
_EXEC_RESERVED = set(" \t\n\"'\\><~|&;$*?#()`")


class DesktopError(Exception):
    """a user facing problem with the launcher entry."""


def applications_dir() -> Path:
    """the per user applications directory, following XDG_DATA_HOME."""
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "applications"


def _exec_arg(arg: str) -> str:
    """one argument of the exec key, quoted only when the spec requires it."""
    if "\n" in arg or "\r" in arg:
        raise DesktopError(f"launcher argument {arg!r} contains a line break")
    # a bare % would start a field code such as %f, so the spec doubles it
    arg = arg.replace("%", "%%")
    if arg and not (_EXEC_RESERVED & set(arg)):
        return arg
    for ch in _EXEC_ESCAPED:
        arg = arg.replace(ch, "\\" + ch)
    # the exec key is itself a string value, so its own escape rule doubles every backslash once more
    return '"' + arg.replace("\\", "\\\\") + '"'


def _value(text: str) -> str:
    """a plain string value; a line break would end the key and start a forged one."""
    if "\n" in text or "\r" in text:
        raise DesktopError(f"launcher value {text!r} contains a line break")
    return text.replace("\\", "\\\\")


def desktop_entry(script: Path, icon: Path, run_args: list[str]) -> str:
    """the text of the desktop entry that runs script with run_args."""
    exec_line = " ".join(_exec_arg(a) for a in [str(script), *run_args])
    return "\n".join([
        "[Desktop Entry]",
        "Type=Application",
        "Version=1.0",
        "Name=Fourscore",
        f"GenericName={GENERIC_NAME}",
        f"Comment={COMMENT}",
        f"Exec={exec_line}",
        f"Icon={_value(str(icon))}",
        "Terminal=false",
        "Categories=Game;Emulator;",
        # sdl never answers the startup notification, so the desktop would show a busy cursor for its timeout
        "StartupNotify=false",
        # ties the qemu window to this entry, so the dock shows the phone icon instead of a generic one
        f"StartupWMClass={launch.APP_ID}",
        "",
    ])


def entry_args(run_args: list[str]) -> list[str]:
    """the run options an entry launches with; a click has no terminal, so failures become notifications."""
    return [*run_args, "--notify"]


def entry_path(apps_dir: Path | None = None) -> Path:
    return (apps_dir if apps_dir is not None else applications_dir()) / DESKTOP_FILE_NAME


def install(run_args: list[str], apps_dir: Path | None = None,
            script: Path = LAUNCHER_SCRIPT, icon: Path = ICON) -> Path:
    """writes the launcher entry and returns its path.

    the file is written under a temporary name and renamed, so the desktop never
    reads a half written entry."""
    if not script.is_file() or not os.access(script, os.X_OK):
        raise DesktopError(f"launcher script {script} not found or not executable")
    if not icon.is_file():
        raise DesktopError(f"launcher icon {icon} not found (make it with tools/skins/make_icon.py)")
    path = entry_path(apps_dir)
    text = desktop_entry(script.resolve(), icon.resolve(), run_args)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".partial")
    try:
        tmp.write_text(text, encoding="utf-8")
        tmp.chmod(0o644)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return path


def uninstall(apps_dir: Path | None = None) -> Path | None:
    """removes the launcher entry; returns its path, or None when none was installed."""
    path = entry_path(apps_dir)
    if not path.exists():
        return None
    path.unlink()
    return path


def upgrade_old_entry(apps_dir: Path | None = None, script: Path = LAUNCHER_SCRIPT, icon: Path = ICON) -> bool:
    """rewrites an installed entry that holds exactly the old default options; True when it did.

    an entry the user installed with options of their own is left alone."""
    path = entry_path(apps_dir)
    if not path.is_file() or not script.is_file() or not icon.is_file():
        return False
    old = desktop_entry(script.resolve(), icon.resolve(), entry_args(list(OLD_DEFAULT_RUN_ARGS)))
    if path.read_text(encoding="utf-8") != old:
        return False
    install(entry_args(list(DEFAULT_RUN_ARGS)), apps_dir=apps_dir, script=script, icon=icon)
    return True
