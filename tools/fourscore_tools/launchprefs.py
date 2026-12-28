"""the options the launcher remembers between launches.

the options screen shows these before every boot and saves what was on screen when
Start was pressed. a command line flag overrides the saved value for that launch and
prefills the screen with it. the location and the web remote keep their own files
(location.json, remote.json), since their commands edit them too.
"""
from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, dataclass, fields, replace
from pathlib import Path

from . import launch
from .devices import DEFAULT_PHONE, DEVICES

FILE_NAME = "launcher.json"
# the ssh switch forwards this host port to the phone's sshd, bound to localhost only
SSH_FORWARD = "tcp::2222-:22"


class PrefsError(Exception):
    pass


@dataclass(frozen=True)
class LaunchPrefs:
    phone: str = DEFAULT_PHONE
    renderer: str = "vulkan"
    skin: str = "black"
    audio: str = "pipewire"
    net: str = "user"
    ssh: bool = False
    # headphones in the jack: ios plays full range stereo instead of tuning for the built in speaker
    headphones: bool = True

    def __post_init__(self) -> None:
        for name, allowed in (("phone", tuple(DEVICES)), ("renderer", launch.RENDERERS), ("skin", launch.SKINS),
                              ("audio", launch.AUDIO_DRIVERS), ("net", launch.NET_MODES)):
            value = getattr(self, name)
            if value not in allowed:
                raise PrefsError(f"{name} {value!r} is not one of {', '.join(allowed)}")
        for name in ("ssh", "headphones"):
            if not isinstance(getattr(self, name), bool):
                raise PrefsError(f"{name} must be true or false")

    def hostfwd(self) -> list[str]:
        """the port forwards these options add; none without a network or an ssh server to reach."""
        return [SSH_FORWARD] if self.ssh and self.net != "none" and DEVICES[self.phone].jailbreak else []


def path(home: Path) -> Path:
    return home / FILE_NAME


def load(home: Path) -> LaunchPrefs:
    """the saved options, or the defaults when none were saved."""
    file = path(home)
    try:
        record = json.loads(file.read_text())
    except FileNotFoundError:
        return LaunchPrefs()
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PrefsError(f"{file} is unreadable ({exc})") from exc
    if not isinstance(record, dict):
        raise PrefsError(f"{file} does not hold launcher options")
    known = {f.name for f in fields(LaunchPrefs)}
    try:
        # keys from a newer version are skipped, so going back a version keeps working
        return LaunchPrefs(**{k: v for k, v in record.items() if k in known})
    except TypeError as exc:
        raise PrefsError(f"{file} does not hold launcher options ({exc})") from exc


def save(home: Path, prefs: LaunchPrefs) -> Path:
    """writes atomically, so a crash never leaves half a file for the next launch."""
    file = path(home)
    home.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=FILE_NAME + ".", dir=home)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps(asdict(prefs), indent=1) + "\n")
        os.replace(tmp, file)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return file


def merged(saved: LaunchPrefs, renderer: str | None = None, skin: str | None = None, audio: str | None = None,
           net: str | None = None, headphones: bool | None = None, phone: str | None = None) -> LaunchPrefs:
    """the saved options with the flags given on the command line laid over them."""
    return replace(saved, phone=phone or saved.phone, renderer=renderer or saved.renderer, skin=skin or saved.skin,
                   audio=audio or saved.audio, net=net or saved.net,
                   headphones=saved.headphones if headphones is None else headphones)
