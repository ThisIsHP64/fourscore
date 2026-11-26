"""frame regression for the sgx535 software renderer.

every job file exported from a capture (fourscore-tools sgx-export --all) is replayed with sgx-replay and the
frame it writes is hashed. golden.json in the job directory keeps the accepted hash and stats per job, so a
renderer change shows exactly which captured renders it altered."""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_REPLAY = ROOT / "qemu" / "hw" / "arm" / "s5l8930" / "sgx" / "sgx-replay"
GOLDEN = "golden.json"
STATS_RE = re.compile(r"(?:vdm|transfer) (?P<ended>ended|NOT ended): (?P<draws>\d+) draws, \d+ prims, \d+ pixels, "
                      r"(?P<skipped>\d+) skipped, (?P<errors>\d+) errors(?:; last: (?P<last>.*))?")
REPLAY_TIMEOUT = 600.0


class RegressError(Exception):
    pass


@dataclass(frozen=True)
class Result:
    job: str
    digest: str
    draws: int
    skipped: int
    errors: int
    ended: bool
    last_error: str

    def golden(self) -> dict[str, object]:
        return {"hash": self.digest, "draws": self.draws, "skipped": self.skipped, "errors": self.errors,
                "ended": self.ended}


@dataclass
class Report:
    results: list[Result] = field(default_factory=list)
    changed: list[str] = field(default_factory=list)
    new: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    updated: bool = False

    @property
    def ok(self) -> bool:
        return self.updated or not (self.changed or self.new or self.missing)

    def format(self) -> str:
        skipped = sum(r.skipped for r in self.results)
        errors = sum(r.errors for r in self.results)
        draws = sum(r.draws for r in self.results)
        lines = [f"{len(self.results)} jobs, {draws} draws, {skipped} skipped, {errors} errors"]
        for r in self.results:
            if r.skipped or r.errors or not r.ended:
                lines.append(f"  {r.job}: {r.skipped} skipped, {r.errors} errors"
                             f"{'' if r.ended else ', vdm not ended'}{'; ' + r.last_error if r.last_error else ''}")
        if self.updated:
            lines.append(f"golden hashes written for {len(self.results)} jobs")
        else:
            lines += [f"  changed: {name}" for name in self.changed]
            lines += [f"  new (no golden): {name}" for name in self.new]
            lines += [f"  missing job: {name}" for name in self.missing]
            lines.append("identical" if self.ok else f"{len(self.changed)} changed, {len(self.new)} new, "
                                                     f"{len(self.missing)} missing")
        return "\n".join(lines)


def parse_stats(stderr: str) -> tuple[int, int, int, bool, str]:
    """draws, skipped, errors, ended and the last error from sgx-replay's summary line."""
    m = STATS_RE.search(stderr)
    if not m:
        raise RegressError(f"sgx-replay printed no summary: {stderr.strip()[-200:]}")
    return (int(m["draws"]), int(m["skipped"]), int(m["errors"]), m["ended"] == "ended",
            (m["last"] or "").strip())


def replay(replay_bin: Path, job: Path, name: str) -> Result:
    env = dict(os.environ, SGX_REPLAY_THREADS="1")
    env.pop("SGX_RENDER_VERBOSE", None)
    try:
        proc = subprocess.run([str(replay_bin), str(job), "-"], capture_output=True, env=env,
                              timeout=REPLAY_TIMEOUT, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RegressError(f"{name}: sgx-replay failed to run: {exc}") from exc
    stderr = proc.stderr.decode(errors="replace")
    if proc.returncode != 0:
        raise RegressError(f"{name}: sgx-replay exited {proc.returncode}: {stderr.strip()[-200:]}")
    draws, skipped, errors, ended, last = parse_stats(stderr)
    return Result(name, hashlib.sha256(proc.stdout).hexdigest(), draws, skipped, errors, ended, last)


def run(jobs_dir: Path, replay_bin: Path, update: bool = False, workers: int = 0) -> Report:
    if not replay_bin.is_file():
        raise RegressError(f"{replay_bin} not built (make -C qemu/hw/arm/s5l8930/sgx)")
    jobs = sorted(jobs_dir.rglob("*.job"))
    if not jobs:
        raise RegressError(f"no .job files under {jobs_dir}")
    names = [str(j.relative_to(jobs_dir)) for j in jobs]
    with ThreadPoolExecutor(max_workers=workers or os.cpu_count() or 1) as pool:
        results = list(pool.map(lambda pair: replay(replay_bin, *pair), zip(jobs, names)))
    report = Report(results=results)
    golden_path = jobs_dir / GOLDEN
    if update:
        golden_path.write_text(json.dumps({r.job: r.golden() for r in results}, indent=1, sort_keys=True) + "\n")
        report.updated = True
        return report
    try:
        golden = json.loads(golden_path.read_text()) if golden_path.is_file() else {}
    except (OSError, json.JSONDecodeError) as exc:
        raise RegressError(f"{golden_path} unreadable: {exc}") from exc
    for r in results:
        if r.job not in golden:
            report.new.append(r.job)
        elif golden[r.job].get("hash") != r.digest:
            report.changed.append(r.job)
    report.missing = sorted(set(golden) - set(names))
    return report
