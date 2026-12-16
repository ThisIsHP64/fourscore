"""bare metal check that tcg's per asid jump caches never run stale code.

builds tests/baremetal/asid_jmp_cache with clang and runs it from flash on the
virt board, once without security extensions and once in secure svc with el3
(how the phone's kernel runs), so both contextidr paths are covered.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SOURCES = ROOT / "tests" / "baremetal" / "asid_jmp_cache"
QEMU = Path(os.environ.get("FOURSCORE_QEMU", ROOT / "build" / "qemu" / "qemu-system-arm"))
CFLAGS = [
    "--target=armv7a-none-eabi",
    "-mcpu=cortex-a7",
    "-marm",
    "-mfloat-abi=soft",
    "-O2",
    "-ffreestanding",
    "-fno-builtin",
    "-nostdlib",
    "-Wall",
    "-Wextra",
    "-Werror",
]


def _need(tool: str) -> str:
    path = shutil.which(tool)
    if path is None:
        pytest.skip(f"{tool} not installed")
    return path


@pytest.fixture(scope="module")
def flash_image(tmp_path_factory: pytest.TempPathFactory) -> Path:
    clang, lld, objcopy = _need("clang"), _need("ld.lld"), _need("llvm-objcopy")
    out = tmp_path_factory.mktemp("asid-jmp-cache")
    objects = []
    for src in ("start.S", "test.c"):
        obj = out / (src + ".o")
        subprocess.run([clang, *CFLAGS, "-c", str(SOURCES / src), "-o", str(obj)], check=True)
        objects.append(str(obj))
    elf = out / "test.elf"
    subprocess.run([lld, "-T", str(SOURCES / "link.ld"), *objects, "-o", str(elf)], check=True)
    image = out / "test.bin"
    subprocess.run([objcopy, "-O", "binary", "--only-section=.text", str(elf), str(image)], check=True)
    return image


@pytest.mark.parametrize("secure", ["off", "on"])
def test_no_stale_code_across_asids(flash_image: Path, secure: str) -> None:
    if not QEMU.is_file():
        pytest.skip(f"qemu not built at {QEMU}")
    cmd = [
        str(QEMU),
        "-L", str(QEMU.parent / "pc-bios"),
        "-M", f"virt,secure={secure},virtualization=off",
        "-cpu", "cortex-a7",
        "-m", "512M",
        "-nographic",
        "-nic", "none",
        "-monitor", "none",
        "-serial", "stdio",
        "-semihosting-config", "enable=on,target=native",
        "-bios", str(flash_image),
    ]
    run = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    assert "PASS" in run.stdout, run.stdout + run.stderr
    assert run.returncode == 0, run.stdout + run.stderr
    expected = "security extensions, scr 0x00000000" if secure == "on" else "no security extensions"
    assert expected in run.stdout
