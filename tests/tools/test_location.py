from __future__ import annotations

import io
import json
import math
import subprocess
import urllib.error
from pathlib import Path
from typing import Any

import pytest

from fourscore_tools import cli, location, paths


@pytest.mark.parametrize("text, lat, lon", [
    ("48.8584, 2.2945", 48.8584, 2.2945),
    ("  -33.8568,151.2153 ", -33.8568, 151.2153),
    ("40.7 -74", 40.7, -74.0),
    ("+90, -180", 90.0, -180.0),
    (".5, 0.", 0.5, 0.0),
])
def test_parse_accepts_decimal_pairs(text: str, lat: float, lon: float) -> None:
    loc = location.parse(text)
    assert (loc.lat, loc.lon, loc.source) == (lat, lon, "typed")


@pytest.mark.parametrize("text", ["", "48.8584", "48.8584, 2.2945, 10", "48°51'N 2°17'E", "nan, 0", "inf, 0",
                                  "1e3, 0", "abc, def", "90.0001, 0", "0, 180.5", "-91, 0"])
def test_parse_rejects_anything_else(text: str) -> None:
    with pytest.raises(location.LocationError):
        location.parse(text)


@pytest.mark.parametrize("lat, lon", [(math.nan, 0.0), (0.0, math.nan), (math.inf, 0.0), (0.0, -math.inf)])
def test_location_rejects_non_finite(lat: float, lon: float) -> None:
    with pytest.raises(location.LocationError):
        location.Location(lat, lon)


def test_location_rejects_bad_accuracy() -> None:
    for bad in (-1.0, math.nan, math.inf):
        with pytest.raises(location.LocationError):
            location.Location(0.0, 0.0, accuracy=bad)


def test_boot_value_and_description() -> None:
    loc = location.Location(48.8583701, -2.2944813, accuracy=25000.0)
    assert loc.boot_value() == "48.858370,-2.294481"
    assert " " not in loc.boot_value()
    assert loc.describe() == "48.858370, -2.294481 (within 25 km)"
    assert location.Location(1.0, 2.0, accuracy=30.0).describe().endswith("(within 30 m)")


def test_save_load_clear_round_trip(tmp_path: Path) -> None:
    home = tmp_path / "home"
    assert location.load(home) is None
    loc = location.Location(41.0, -73.0, "geoclue", 25000.0)
    location.save(home, loc)
    assert location.load(home) == loc
    assert [p.name for p in home.iterdir()] == [location.FILE_NAME]
    assert location.clear(home) and location.load(home) is None
    assert not location.clear(home)


@pytest.mark.parametrize("content", ["{", "[]", '{"lat": 1}', '{"lat": 100, "lon": 0}', '{"lat": "x", "lon": 0}',
                                     b"\xff\xfe"])
def test_load_reports_damaged_files(tmp_path: Path, content: str | bytes) -> None:
    file = location.path(tmp_path)
    if isinstance(content, bytes):
        file.write_bytes(content)
    else:
        file.write_text(content)
    with pytest.raises(location.LocationError, match="fourscore location"):
        location.load(tmp_path)


def _completed(stdout: str = "", stderr: str = "", code: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], code, stdout, stderr)


def test_geoclue_success_runs_isolated_system_python(tmp_path: Path) -> None:
    seen: dict[str, Any] = {}

    def run(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        seen["argv"], seen["kw"] = argv, kw
        return _completed(json.dumps({"lat": 41.4, "lon": -73.3, "accuracy": 25000.0}))

    loc = location.from_geoclue(timeout=5, run=run, python="/bin/sh")
    assert (loc.lat, loc.lon, loc.source, loc.accuracy) == (41.4, -73.3, "geoclue", 25000.0)
    assert seen["argv"][1] == "-I" and seen["argv"][-1] == location.GEOCLUE_APP_ID
    assert seen["kw"]["timeout"] == 5


@pytest.mark.parametrize("result, match", [
    (_completed(json.dumps({"error": "denied by agent"})), "denied by agent"),
    (_completed("not json"), "unreadable"),
    (_completed(json.dumps({"lat": 200, "lon": 0})), "latitude"),
    (_completed("", "Traceback\nRuntimeError: boom", 1), "boom"),
    (_completed(json.dumps([1, 2])), "no location"),
])
def test_geoclue_failures_become_location_errors(result: subprocess.CompletedProcess[str], match: str) -> None:
    with pytest.raises(location.LocationError, match=match):
        location.from_geoclue(run=lambda *a, **k: result, python="/bin/sh")


def test_geoclue_timeout_and_missing_python() -> None:
    def slow(*a: Any, **k: Any) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired("python3", 1)

    with pytest.raises(location.LocationError, match="within"):
        location.from_geoclue(run=slow, python="/bin/sh")
    with pytest.raises(location.LocationError, match="system python"):
        location.from_geoclue(python="/nonexistent/python3")


class _Reply(io.BytesIO):
    def __enter__(self) -> "_Reply":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def test_ip_lookup_uses_https_and_parses_loc() -> None:
    seen: dict[str, Any] = {}

    def opener(request: Any, timeout: float) -> _Reply:
        seen["url"], seen["timeout"] = request.full_url, timeout
        return _Reply(json.dumps({"city": "Somewhere", "loc": "41.4141,-73.3036"}).encode())

    loc = location.from_ip(timeout=3, opener=opener)
    assert (loc.lat, loc.lon, loc.source) == (41.4141, -73.3036, "ip")
    assert seen["url"].startswith("https://") and seen["timeout"] == 3


@pytest.mark.parametrize("body", [b"{}", b"not json", b'{"loc": "1"}', b'{"loc": "x,y"}', b'{"loc": "95,0"}',
                                  b"x" * (location.IP_MAX_BYTES + 10)])
def test_ip_lookup_rejects_bad_replies(body: bytes) -> None:
    with pytest.raises(location.LocationError):
        location.from_ip(opener=lambda r, timeout: _Reply(body))


def test_ip_lookup_network_errors() -> None:
    def down(request: Any, timeout: float) -> _Reply:
        raise urllib.error.URLError("no route")

    with pytest.raises(location.LocationError, match="could not reach"):
        location.from_ip(opener=down)


def test_location_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv(paths.HOME_ENV, str(tmp_path))
    assert cli.main(["location"]) == 0
    assert "no location" in capsys.readouterr().out
    assert cli.main(["location", "48.8584,", "2.2945"]) == 0
    assert location.load(tmp_path) == location.Location(48.8584, 2.2945)
    assert cli.main(["location"]) == 0
    assert "48.858400, 2.294500" in capsys.readouterr().out
    assert cli.main(["location", "1", "2", "--clear"]) == 2
    assert location.load(tmp_path) is not None
    assert cli.main(["location", "100", "0"]) == 1
    assert location.load(tmp_path) == location.Location(48.8584, 2.2945)
    assert cli.main(["location", "--clear"]) == 0
    assert location.load(tmp_path) is None


def test_location_command_here(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(paths.HOME_ENV, str(tmp_path))
    monkeypatch.setattr(location, "from_geoclue", lambda: location.Location(1.5, 2.5, "geoclue"))
    assert cli.main(["location", "--here"]) == 0
    assert location.load(tmp_path) == location.Location(1.5, 2.5, "geoclue")
