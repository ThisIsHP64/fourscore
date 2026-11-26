from __future__ import annotations

import json
import stat
from pathlib import Path

import pytest

from fourscore_tools import sgxregress

SUMMARY = "640x960 vdm ended: 12 draws, 30 prims, 9000 pixels, 1 skipped, 2 errors; last: texture at 0x1 unmapped\n"


def test_parse_stats_reads_the_summary_line() -> None:
    assert sgxregress.parse_stats("noise\n" + SUMMARY) == (12, 1, 2, True, "texture at 0x1 unmapped")


def test_parse_stats_without_errors_and_not_ended() -> None:
    line = "640x960 vdm NOT ended: 3 draws, 4 prims, 5 pixels, 0 skipped, 0 errors\n"
    assert sgxregress.parse_stats(line) == (3, 0, 0, False, "")


def test_parse_stats_reads_a_transfer_summary() -> None:
    line = "128x128 downscaled transfer ended: 2 draws, 4 prims, 32768 pixels, 0 skipped, 0 errors\n"
    assert sgxregress.parse_stats(line) == (2, 0, 0, True, "")


def test_parse_stats_rejects_missing_summary() -> None:
    with pytest.raises(sgxregress.RegressError):
        sgxregress.parse_stats("segfault\n")


def fake_replay(tmp_path: Path, frame: str) -> Path:
    """a stand in sgx-replay that prints a fixed summary and frame."""
    script = tmp_path / "sgx-replay"
    script.write_text(f"#!/bin/sh\nprintf '%s' '{SUMMARY}' >&2\nprintf '{frame}'\n")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script


def test_run_update_then_compare(tmp_path: Path) -> None:
    jobs = tmp_path / "jobs"
    (jobs / "run1").mkdir(parents=True)
    (jobs / "run1" / "00001.job").write_bytes(b"x")
    replay = fake_replay(tmp_path, "frame-a")

    report = sgxregress.run(jobs, replay, update=True, workers=1)
    assert report.ok and report.updated
    golden = json.loads((jobs / sgxregress.GOLDEN).read_text())
    assert golden["run1/00001.job"]["skipped"] == 1

    assert sgxregress.run(jobs, replay, workers=1).ok
    changed = sgxregress.run(jobs, fake_replay(tmp_path, "frame-b"), workers=1)
    assert not changed.ok and changed.changed == ["run1/00001.job"]


def test_run_needs_jobs(tmp_path: Path) -> None:
    with pytest.raises(sgxregress.RegressError):
        sgxregress.run(tmp_path, fake_replay(tmp_path, "f"), workers=1)
