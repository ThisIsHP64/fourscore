"""bare metal check that sev wakes every core that sleeps in wfe, on the virt board with two cores."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SOURCES = ROOT / "tests" / "baremetal" / "wfe_sev"
LINK_SCRIPT = ROOT / "tests" / "baremetal" / "asid_jmp_cache" / "link.ld"
QEMU = Path(os.environ.get("FOURSCORE_QEMU", ROOT / "build" / "qemu" / "qemu-system-arm"))
CFLAGS = ["--target=armv7a-none-eabi", "-mcpu=cortex-a7", "-marm", "-mfloat-abi=soft", "-O2", "-ffreestanding",
          "-fno-builtin", "-nostdlib", "-Wall", "-Wextra", "-Werror"]


def _need(tool: str) -> str:
    path = shutil.which(tool)
    if path is None:
        pytest.skip(f"{tool} not installed")
    return path


def test_no_lost_wake_up(tmp_path: Path) -> None:
    if not QEMU.is_file():
        pytest.skip(f"qemu not built at {QEMU}")
    clang, lld, objcopy = _need("clang"), _need("ld.lld"), _need("llvm-objcopy")
    objects = []
    for src in (SOURCES / "start.S", SOURCES / "test.c"):
        obj = tmp_path / (src.name + ".o")
        subprocess.run([clang, *CFLAGS, "-c", str(src), "-o", str(obj)], check=True)
        objects.append(str(obj))
    elf, image = tmp_path / "test.elf", tmp_path / "test.bin"
    subprocess.run([lld, "-T", str(LINK_SCRIPT), *objects, "-o", str(elf)], check=True)
    subprocess.run([objcopy, "-O", "binary", "--only-section=.text", str(elf), str(image)], check=True)
    run = subprocess.run(
        [str(QEMU), "-L", str(ROOT / "build" / "qemu" / "pc-bios"), "-M", "virt,secure=off,virtualization=off",
         "-cpu", "cortex-a7", "-smp", "2", "-accel", "tcg,thread=multi", "-m", "512M", "-nographic", "-nic", "none",
         "-monitor", "none", "-serial", "stdio", "-semihosting-config", "enable=on,target=native",
         "-bios", str(image)],
        capture_output=True, text=True, timeout=60)
    assert "PASS" in run.stdout, run.stdout + run.stderr
    assert run.returncode == 0, run.stdout + run.stderr
