"""the default location the emulated phone reports.

the phone has no gps, cell or real wi-fi to locate itself with, so the host
chooses a position: from this computer through geoclue (linux's location
service), from an ip lookup the user asks for, or typed in. it is stored in the
data home and handed to the phone at every boot as a kernel boot argument, which
the guest helper fslocate (tools/guestlocation) feeds to locationd's simulation
service. a change takes effect at the next boot.
"""
from __future__ import annotations

import json
import math
import os
import re
import subprocess
import tempfile
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from . import launch

FILE_NAME = "location.json"
# the boot argument fslocate reads; its value is LAT,LON in decimal degrees
BOOT_ARG = launch.LOCATION_BOOT_ARG
# six decimals is about 0.1 m, finer than any source here
DECIMALS = 6

# geoclue runs on the system python, whose gi bindings the project's venv does not have
SYSTEM_PYTHON = "/usr/bin/python3"
# geoclue asks the desktop's agent, which knows the app by its desktop file id (see desktop.py)
GEOCLUE_APP_ID = launch.APP_ID
GEOCLUE_TIMEOUT = 30.0
# prints one json object: lat, lon and accuracy in metres, or error
GEOCLUE_SCRIPT = r"""
import json, sys
try:
    import gi
    gi.require_version("Geoclue", "2.0")
    from gi.repository import Geoclue, GLib
except (ImportError, ValueError) as exc:
    print(json.dumps({"error": "geoclue's python bindings are not installed (%s)" % exc}))
    sys.exit(0)
try:
    simple = Geoclue.Simple.new_sync(sys.argv[1], Geoclue.AccuracyLevel.EXACT, None)
except GLib.Error as exc:
    print(json.dumps({"error": exc.message}))
    sys.exit(0)
loc = simple.get_location()
print(json.dumps({"lat": loc.get_property("latitude"), "lon": loc.get_property("longitude"),
                  "accuracy": loc.get_property("accuracy")}))
"""

# the ip lookup sends this computer's public ip address to a third party, so it only runs when asked
IP_SERVICE = "ipinfo.io"
IP_URL = "https://ipinfo.io/json"
IP_TIMEOUT = 15.0
# a location reply is a few hundred bytes; anything far larger is not one
IP_MAX_BYTES = 64 << 10

_NUMBER = r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)"
_PAIR = re.compile(rf"^\s*({_NUMBER})\s*(?:,\s*|\s+)({_NUMBER})\s*$")

Runner = Callable[..., "subprocess.CompletedProcess[str]"]
Opener = Callable[..., Any]


class LocationError(Exception):
    """raised when a location is out of range, unreadable, or a source cannot provide one."""


@dataclass(frozen=True)
class Location:
    lat: float
    lon: float
    # where it came from: "typed", "geoclue" or "ip"
    source: str = "typed"
    # radius in metres the source vouches for, when it says
    accuracy: float | None = None

    def __post_init__(self) -> None:
        check(self.lat, self.lon)
        if self.accuracy is not None and not (math.isfinite(self.accuracy) and self.accuracy >= 0):
            raise LocationError(f"accuracy {self.accuracy} is not a distance")

    def boot_value(self) -> str:
        return f"{self.lat:.{DECIMALS}f},{self.lon:.{DECIMALS}f}"

    def describe(self) -> str:
        text = f"{self.lat:.{DECIMALS}f}, {self.lon:.{DECIMALS}f}"
        if self.accuracy is not None:
            text += f" (within {_distance(self.accuracy)})"
        return text


def _distance(metres: float) -> str:
    return f"{metres / 1000:.0f} km" if metres >= 10_000 else f"{metres:.0f} m"


def check(lat: float, lon: float) -> None:
    # the comparisons are false for nan, so nan is rejected with the out of range values
    if not (-90.0 <= lat <= 90.0):
        raise LocationError(f"latitude {lat} is not between -90 and 90")
    if not (-180.0 <= lon <= 180.0):
        raise LocationError(f"longitude {lon} is not between -180 and 180")


def parse(text: str, source: str = "typed") -> Location:
    """reads "latitude, longitude" in decimal degrees, as map sites copy them."""
    match = _PAIR.match(text)
    if match is None:
        raise LocationError(f"{text.strip()!r} is not \"latitude, longitude\" in decimal degrees, "
                            "such as 48.8584, 2.2945")
    return Location(float(match.group(1)), float(match.group(2)), source)


def path(home: Path) -> Path:
    return home / FILE_NAME


def load(home: Path) -> Location | None:
    """the saved location, or None when there is none."""
    file = path(home)
    try:
        record = json.loads(file.read_text())
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise LocationError(f"{file} is unreadable ({exc}); set the location again with ./fourscore location") \
            from exc
    try:
        accuracy = record.get("accuracy")
        return Location(float(record["lat"]), float(record["lon"]), str(record.get("source", "typed")),
                        None if accuracy is None else float(accuracy))
    except (AttributeError, KeyError, TypeError, ValueError, LocationError) as exc:
        raise LocationError(f"{file} does not hold a location ({exc}); set it again with ./fourscore location") \
            from exc


def save(home: Path, loc: Location) -> Path:
    """writes the location atomically, so a crash never leaves half a file for the next boot."""
    home.mkdir(parents=True, exist_ok=True)
    record: dict[str, object] = {"lat": loc.lat, "lon": loc.lon, "source": loc.source}
    if loc.accuracy is not None:
        record["accuracy"] = loc.accuracy
    fd, tmp = tempfile.mkstemp(prefix=FILE_NAME + ".", dir=home)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps(record, indent=1) + "\n")
        os.replace(tmp, path(home))
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return path(home)


def clear(home: Path) -> bool:
    """removes the saved location; True when there was one."""
    try:
        path(home).unlink()
    except FileNotFoundError:
        return False
    return True


def _from_record(record: object, source: str) -> Location:
    if not isinstance(record, dict):
        raise LocationError(f"{source} gave no location")
    if "error" in record:
        raise LocationError(f"{source} gave no location: {record['error']}")
    try:
        accuracy = record.get("accuracy")
        return Location(float(record["lat"]), float(record["lon"]), source,
                        None if accuracy is None else float(accuracy))
    except (KeyError, TypeError, ValueError) as exc:
        raise LocationError(f"{source} gave an unusable location ({exc})") from exc


def from_geoclue(timeout: float = GEOCLUE_TIMEOUT, run: Runner = subprocess.run,
                 python: str = SYSTEM_PYTHON) -> Location:
    """asks geoclue for this computer's location; the desktop may ask the user to allow it first."""
    if not os.access(python, os.X_OK):
        raise LocationError(f"geoclue needs the system python at {python}")
    try:
        done = run([python, "-I", "-c", GEOCLUE_SCRIPT, GEOCLUE_APP_ID], capture_output=True, text=True,
                   timeout=timeout)
    except subprocess.TimeoutExpired:
        raise LocationError(f"geoclue found no location within {timeout:.0f} s") from None
    except OSError as exc:
        raise LocationError(f"could not ask geoclue: {exc}") from exc
    if done.returncode != 0:
        detail = done.stderr.strip().splitlines()[-1] if done.stderr.strip() else f"exit status {done.returncode}"
        raise LocationError(f"geoclue failed: {detail}")
    try:
        record = json.loads(done.stdout)
    except json.JSONDecodeError as exc:
        raise LocationError(f"geoclue gave an unreadable answer ({exc})") from exc
    return _from_record(record, "geoclue")


def from_ip(timeout: float = IP_TIMEOUT, opener: Opener = urllib.request.urlopen) -> Location:
    """looks the location up from this computer's public ip address at IP_SERVICE (city level at best)."""
    request = urllib.request.Request(IP_URL, headers={"Accept": "application/json", "User-Agent": "fourscore"})
    try:
        with opener(request, timeout=timeout) as reply:
            body = reply.read(IP_MAX_BYTES + 1)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise LocationError(f"could not reach {IP_SERVICE}: {exc}") from exc
    if len(body) > IP_MAX_BYTES:
        raise LocationError(f"{IP_SERVICE} sent an oversized reply")
    try:
        record = json.loads(body)
        lat, lon = str(record["loc"]).split(",")
        return Location(float(lat), float(lon), "ip")
    except (json.JSONDecodeError, UnicodeDecodeError, KeyError, TypeError, ValueError) as exc:
        raise LocationError(f"{IP_SERVICE} gave no usable location ({exc})") from exc
