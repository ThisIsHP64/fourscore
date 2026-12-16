"""bare metal check that tcg's per asid softmmu tlbs never serve an invalidated translation.

builds tests/baremetal/asid_tlb (with the asid_jmp_cache program's reset code and
link script) and runs it from flash on the virt board, without and with security
extensions (the phone's kernel runs in secure svc), with the asid tlb sets on and
off so both switch paths are covered.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SOURCES = ROOT / "tests" / "baremetal" / "asid_tlb"
SHARED = ROOT / "tests" / "baremetal" / "asid_jmp_cache"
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
    out = tmp_path_factory.mktemp("asid-tlb")
    objects = []
    for src in (SHARED / "start.S", SOURCES / "test.c"):
        obj = out / (src.name + ".o")
        subprocess.run([clang, *CFLAGS, "-c", str(src), "-o", str(obj)], check=True)
        objects.append(str(obj))
    elf = out / "test.elf"
    subprocess.run([lld, "-T", str(SHARED / "link.ld"), *objects, "-o", str(elf)], check=True)
    image = out / "test.bin"
    subprocess.run([objcopy, "-O", "binary", "--only-section=.text", str(elf), str(image)], check=True)
    return image


@pytest.mark.parametrize("asid_tlb", ["on", "off"])
@pytest.mark.parametrize("secure", ["off", "on"])
def test_no_stale_translation_across_asids(flash_image: Path, secure: str, asid_tlb: str) -> None:
    if not QEMU.is_file():
        pytest.skip(f"qemu not built at {QEMU}")
    cmd = [
        str(QEMU),
        "-L", str(QEMU.parent / "pc-bios"),
        "-M", f"virt,secure={secure},virtualization=off",
        "-cpu", "cortex-a7",
        "-global", f"cortex-a7-arm-cpu.asid-tlb={asid_tlb}",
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
