from __future__ import annotations

import dataclasses
import struct

import pytest

from fourscore_tools import kernelboot, launch
from fourscore_tools.cli import build_parser
from fourscore_tools.devicetree import DtNode
from fourscore_tools.devices import IPHONE4, Memory, TreeValue


def test_memory_layout_is_derived_from_the_top_of_dram() -> None:
    mem = Memory(virt_base=0x80000000, phys_base=0x40000000, dram_size=0x1000000, vram_size=0x200000,
                 pram_size=0x100000, reserved_top=0x400000)
    assert mem.usable_size == 0xC00000
    assert mem.vram_base == 0x40C00000 and mem.pram_base == 0x40E00000


def test_iphone4_reserved_area_fits_in_dram() -> None:
    mem = IPHONE4.memory
    assert mem.pram_base + mem.pram_size <= mem.phys_base + mem.dram_size
    assert IPHONE4.panel.row_bytes * IPHONE4.panel.height <= mem.vram_size


def test_tree_values_name_each_property_once() -> None:
    names = [(v.path, v.name) for v in IPHONE4.tree_values]
    assert len(names) == len(set(names))


def test_tree_value_kinds() -> None:
    root = DtNode(props={"name": b"device-tree\x00", "text": bytes(8), "word": bytes(4), "raw": bytes(6)})
    for name, value in (("text", "abc"), ("word", 0x11223344), ("raw", b"\x01\x02\x03\x04\x05\x06")):
        kernelboot._set_value(root, TreeValue("/", name, value))
    assert root.props["text"] == b"abc" + bytes(5)
    assert root.props["word"] == struct.pack("<I", 0x11223344)
    assert root.props["raw"] == b"\x01\x02\x03\x04\x05\x06"


@pytest.mark.parametrize("entry", [
    TreeValue("/", "text", "eight ch"),  # no room for the terminator
    TreeValue("/", "raw", b"\x01"),
    TreeValue("/", "missing", 1),
    TreeValue("/", "missing", "x"),
    TreeValue("/nowhere", "word", 1),
])
def test_tree_values_that_do_not_fit_are_refused(entry: TreeValue) -> None:
    root = DtNode(props={"name": b"device-tree\x00", "text": bytes(8), "word": bytes(4), "raw": bytes(6)})
    with pytest.raises(kernelboot.KernelBootError):
        kernelboot._set_value(root, entry)


def test_boot_args_follow_the_profile() -> None:
    device = dataclasses.replace(
        IPHONE4, panel=dataclasses.replace(IPHONE4.panel, width=320, height=480),
        memory=dataclasses.replace(IPHONE4.memory, phys_base=0x80000000), boot_args_version=7)
    args = kernelboot.pack_boot_args(0, 0, 0, "", video=True, device=device)
    assert struct.unpack_from("<HHII", args) == (2, 7, 0x80000000, 0x80000000)
    assert struct.unpack_from("<6I", args, 20) == (device.memory.vram_base, 1, 1280, 320, 480, 32)


def test_launch_uses_the_profile_machine() -> None:
    cfg = launch.LaunchConfig(device=dataclasses.replace(IPHONE4, machine="other"), skin="none")
    assert any(arg.startswith("other,boot-bundle=") for arg in launch.build_argv(cfg))


def test_kernel_patch_flags_exist() -> None:
    flags = [*IPHONE4.kernel_patches, *IPHONE4.jailbreak_kernel_patches]
    build_parser().parse_args(["kernel-patch", "--kernel", "k", "--out", "o", *flags])
