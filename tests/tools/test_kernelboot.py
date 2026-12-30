from __future__ import annotations

import struct
from pathlib import Path

import pytest

from fourscore_tools import devicetree as dt
from fourscore_tools import kernelboot as kb
from fourscore_tools import macho
from fourscore_tools.devices import IPHONE4

MEM = IPHONE4.memory
NAND_NODE = "/arm-io/flash-controller0/disk"
LCD_NODE = "/arm-io/mipi-dsim/lcd"
NAND_U32_PROPS = [v.name for v in IPHONE4.tree_values if v.path == NAND_NODE and isinstance(v.value, int)]

ROOT = Path(__file__).resolve().parents[2]
REAL_KERNEL = ROOT / "firmware/decrypted/kernelcache.release.n90.macho"
REAL_DT = ROOT / "firmware/decrypted/DeviceTree.n90ap.img3.dec"


def _node(name: str, parent: dt.DtNode | None = None, **props: bytes) -> dt.DtNode:
    node = dt.DtNode(props={"name": name.encode() + b"\x00", **props}, parent=parent)
    if parent is not None:
        parent.children.append(node)
    return node


def _tree() -> dt.DtNode:
    z = bytes
    root = _node("device-tree", **{
        "clock-frequency": z(4), "platform-name": z(32), "model-number": z(32),
        "region-info": z(32), "serial-number": z(32), "mlb-serial-number": z(32)})
    _node("chosen", root, **{
        "firmware-version": z(256), "root-matching": z(256), "chip-id": z(4), "board-id": z(4),
        "unique-chip-id": z(8), "die-id": z(8), "display-scale": z(4), "display-rotation": z(4),
        "debug-enabled": z(4), "secure-boot": z(4), "production-cert": z(4),
        "development-cert": z(4), "system-trusted": z(4)})
    cpus = _node("cpus", root)
    _node("cpu0", cpus, **{k: z(4) for k in (
        "clock-frequency", "memory-frequency", "bus-frequency", "peripheral-frequency",
        "fixed-frequency", "timebase-frequency", "cpu-version")})
    _node("arm-io", root, **{"clock-frequencies": z(256), "usbphy-frequency": z(4),
                             "chip-revision": z(4)})
    flash = _node("flash-controller0", root.children[-1])
    disk_props = {name: z(4) for name in NAND_U32_PROPS}
    disk_props["device-readid"] = z(8)
    _node("disk", flash, **disk_props)
    _node("sdio", root.children[-1], **{"local-mac-address": z(6)})
    i2c2 = _node("i2c2", root.children[-1])
    _node("accelerometer", i2c2, **{"accel-sensitivity-calibration": z(40)})
    dsim = _node("mipi-dsim", root.children[-1])
    _node("lcd", dsim, **{"lcd-panel-id": z(4)})
    _node("memory", root, reg=z(8))
    _node("vram", root, reg=z(8))
    _node("pram", root, reg=z(8))
    return root


def _kernel(entry: int | None = 0x80002010) -> macho.MachO:
    blob = bytes(range(256)) * 32
    segs = [macho.Segment("__TEXT", 0x80001000, 0x3000, 0, 0x1000),
            macho.Segment("__DATA", 0x80004000, 0x2000, 0x1000, 0x800),
            macho.Segment("__LAST", 0x80006000, 0, 0, 0)]
    return macho.MachO(12, 2, segs, blob, entry)


def test_bundle_round_trip() -> None:
    b = kb.Bundle(0x40002010, 0x40010000, [kb.BundleSegment(0x40001000, b"abc"),
                                          kb.BundleSegment(0x40005000, b"")])
    assert kb.Bundle.parse(b.serialize()) == b


@pytest.mark.parametrize("blob", [b"", b"FSBT", b"XXXX" + bytes(16), kb.BUNDLE_HEADER.pack(b"FSBT", 1, 0, 0, 5)])
def test_bundle_rejects_malformed(blob: bytes) -> None:
    with pytest.raises(kb.KernelBootError):
        kb.Bundle.parse(blob)


def test_bundle_rejects_truncated_data() -> None:
    good = kb.Bundle(1, 2, [kb.BundleSegment(0x40000000, b"0123456789")]).serialize()
    with pytest.raises(kb.KernelBootError):
        kb.Bundle.parse(good[:-3])


def test_layout_and_boot_args() -> None:
    bundle = kb.build_bundle(_kernel(), _tree())
    assert bundle.entry == 0x40002010
    by_phys = {s.phys: s.data for s in bundle.segments}
    assert by_phys[0x40001000] == _kernel().blob[0:0x1000]
    assert by_phys[0x40004000] == _kernel().blob[0x1000:0x1800]
    args = by_phys[bundle.r0]
    assert len(args) == kb.BOOT_ARGS_BYTES
    rev, ver, virt, phys, mem, top = struct.unpack_from("<HHIIII", args, 0)
    assert (rev, ver, virt, phys, mem) == (2, 3, MEM.virt_base, MEM.phys_base, MEM.usable_size)
    assert top % kb.TTB_ALIGN == 0
    dt_ptr, dt_len = struct.unpack_from("<II", args, 48)
    dt_phys = dt_ptr - MEM.virt_base + MEM.phys_base
    assert dt_phys % kb.PAGE == 0 and dt_phys >= 0x40006000
    assert len(by_phys[dt_phys]) == dt_len
    # everything the kernel is told about sits below the page table area
    assert dt_phys + dt_len <= bundle.r0 and bundle.r0 + kb.BOOT_ARGS_BYTES <= top
    assert args[56:56 + 256].split(b"\x00")[0].decode() == kb.DEFAULT_COMMAND_LINE
    assert struct.unpack_from("<II", args, 312) == (0, MEM.dram_size)


def test_physical_pointer_option() -> None:
    bundle = kb.build_bundle(_kernel(), _tree(), kb.BootConfig(pointers_virtual=False))
    args = next(s.data for s in bundle.segments if s.phys == bundle.r0)
    dt_ptr, dt_len = struct.unpack_from("<II", args, 48)
    assert dt_ptr < MEM.virt_base and len(next(s.data for s in bundle.segments if s.phys == dt_ptr)) == dt_len


def test_devicetree_is_patched_and_memory_map_matches_layout() -> None:
    bundle = kb.build_bundle(_kernel(), _tree(), kb.BootConfig(ecid=0x1122334455667788, serial_number="SER123"))
    args = next(s.data for s in bundle.segments if s.phys == bundle.r0)
    dt_ptr, dt_len = struct.unpack_from("<II", args, 48)
    blob = next(s.data for s in bundle.segments if s.phys == dt_ptr - MEM.virt_base + MEM.phys_base)
    root = dt.parse(blob)
    chosen = root.find("/chosen")
    assert chosen is not None
    assert chosen.props["chip-id"] == struct.pack("<I", 0x8930)
    assert chosen.props["unique-chip-id"] == struct.pack("<Q", 0x1122334455667788)
    assert chosen.props["debug-enabled"] == struct.pack("<I", 1)
    assert chosen.string("firmware-version") == "iBoot-1219.62.16"
    assert "Partition ID" in (chosen.string("root-matching") or "")
    assert root.string("serial-number") == "SER123"
    sdio = root.find("/arm-io/sdio")
    assert sdio is not None and sdio.props["local-mac-address"] == kb.DEFAULT_WIFI_MAC
    accel = root.find("/arm-io/i2c2/accelerometer")
    assert accel is not None
    assert accel.u32s("accel-sensitivity-calibration") == [0x10000, 0, 0, 0, 0x10000, 0, 0, 0, 0x10000, 0]
    cpu = root.find("/cpus/cpu0")
    assert cpu is not None and cpu.u32s("clock-frequency") == [800000000]
    assert cpu.u32s("timebase-frequency") == [24000000]
    table = root.find("/arm-io")
    assert table is not None
    freqs = table.u32s("clock-frequencies")
    assert len(freqs) == 64 and freqs[:3] == [24000000, 800000000, 500000000] and freqs[60:] == [0] * 4
    assert root.find("/memory").u32s("reg") == [MEM.phys_base, MEM.usable_size]  # type: ignore[union-attr]
    assert root.find("/vram").u32s("reg") == [MEM.vram_base, MEM.vram_size]  # type: ignore[union-attr]
    assert root.find("/pram").u32s("reg") == [MEM.pram_base, MEM.pram_size]  # type: ignore[union-attr]
    # the reserved area ends exactly at the top of dram and sits above everything usable
    assert MEM.pram_base + MEM.pram_size <= MEM.phys_base + MEM.dram_size
    assert MEM.vram_base == MEM.phys_base + MEM.usable_size
    disk = root.find("/arm-io/flash-controller0/disk")
    assert disk is not None
    assert disk.u32s("#ce") == [4] and disk.u32s("#ce-blocks") == [4152]
    assert disk.u32s("#page-bytes") == [8192] and disk.u32s("vendor-type") == [0x100014]
    assert disk.props["device-readid"] == struct.pack("<Q", 0x000043547294D7EC)
    # no timing word may stay zero, the kernel divides by some of them
    assert all(disk.u32s(n)[0] for n in NAND_U32_PROPS)
    lcd = root.find(LCD_NODE)
    assert lcd is not None and lcd.u32s("lcd-panel-id") == [1]
    mm = root.find("/chosen/memory-map")
    assert mm is not None
    assert struct.unpack("<II", mm.props["DeviceTree"]) == (dt_ptr - MEM.virt_base + MEM.phys_base, dt_len)
    assert struct.unpack("<II", mm.props["BootArgs"]) == (bundle.r0, kb.BOOT_ARGS_BYTES)
    assert struct.unpack("<II", mm.props["Kernel"]) == (0x40001000, 0x5000)


def test_errors() -> None:
    with pytest.raises(kb.KernelBootError):
        kb.build_bundle(_kernel(entry=None), _tree())
    bad = _kernel()
    bad.segments.append(macho.Segment("__BAD", 0x1000, 0x1000, 0, 0))
    with pytest.raises(kb.KernelBootError):
        kb.build_bundle(bad, _tree())
    with pytest.raises(kb.KernelBootError):
        kb.build_bundle(_kernel(), _tree(), kb.BootConfig(command_line="x" * 300))
    tree = _tree()
    chosen = tree.find("/chosen")
    assert chosen is not None
    del chosen.props["chip-id"]
    with pytest.raises(kb.KernelBootError):
        kb.build_bundle(_kernel(), tree)


@pytest.mark.skipif(not (REAL_KERNEL.exists() and REAL_DT.exists()), reason="firmware not extracted")
def test_real_firmware_bundle() -> None:
    kernel = macho.MachO.parse(REAL_KERNEL.read_bytes())
    tree = dt.parse(REAL_DT.read_bytes())
    assert dt.serialize(tree) == REAL_DT.read_bytes()
    bundle = kb.build_bundle(kernel, tree)
    assert bundle.entry == 0x4007A058
    assert bundle.r0 % kb.PAGE == 0
    args = next(s.data for s in bundle.segments if s.phys == bundle.r0)
    top = struct.unpack_from("<I", args, 16)[0]
    assert top % kb.TTB_ALIGN == 0 and top > 0x40B4F000
    for seg in bundle.segments:
        assert MEM.phys_base <= seg.phys and seg.phys + len(seg.data) <= top


def test_video_block_describes_the_vram_framebuffer() -> None:
    bundle = kb.build_bundle(_kernel(), _tree())
    args = next(s.data for s in bundle.segments if s.phys == bundle.r0)
    base, display, rowbytes, width, height, depth = struct.unpack_from("<6I", args, 20)
    assert (base, display) == (MEM.vram_base, kb.VIDEO_GRAPHICS_MODE)
    assert (rowbytes, width, height, depth) == (2560, 640, 960, 32)
    assert rowbytes * height <= MEM.vram_size
    # nothing but the framebuffer words changed
    assert struct.unpack_from("<I", args, 44) == (0,)


def test_no_video_leaves_the_block_empty() -> None:
    bundle = kb.build_bundle(_kernel(), _tree(), kb.BootConfig(video=False))
    args = next(s.data for s in bundle.segments if s.phys == bundle.r0)
    assert args[20:44] == bytes(24)


def test_logo_becomes_a_vram_segment() -> None:
    logo = bytes([1, 2, 3, 0]) * 16
    bundle = kb.build_bundle(_kernel(), _tree(), kb.BootConfig(logo=logo))
    assert next(s.data for s in bundle.segments if s.phys == MEM.vram_base) == logo
    assert not any(s.phys == MEM.vram_base for s in kb.build_bundle(_kernel(), _tree()).segments)
    with pytest.raises(kb.KernelBootError):
        kb.build_bundle(_kernel(), _tree(), kb.BootConfig(logo=bytes(MEM.vram_size + 4)))


def test_default_command_line_relaxes_code_signing() -> None:
    # patched system binaries only run when amfi accepts these, see kernelboot.CODE_SIGNING_ARGS
    words = kb.DEFAULT_COMMAND_LINE.split()
    assert "cs_enforcement_disable=1" in words and "amfi_get_out_of_my_way=1" in words
    assert len(kb.DEFAULT_COMMAND_LINE) < kb.COMMAND_LINE_BYTES


def test_wifi_mac_must_be_six_bytes() -> None:
    with pytest.raises(kb.KernelBootError):
        kb.build_bundle(_kernel(), _tree(), kb.BootConfig(wifi_mac=b"\x02\x00"))


def _bundle_tree(bundle: kb.Bundle) -> dt.DtNode:
    args = next(s.data for s in bundle.segments if s.phys == bundle.r0)
    dt_ptr = struct.unpack_from("<I", args, 48)[0]
    return dt.parse(next(s.data for s in bundle.segments if s.phys == dt_ptr - MEM.virt_base + MEM.phys_base))


def test_drop_nodes_removes_whole_subtrees() -> None:
    tree = _tree()
    sdio = tree.find("/arm-io/sdio")
    assert sdio is not None and sdio.parent is not None
    parent = sdio.parent
    kb.drop_devicetree_nodes(tree, ("/arm-io/sdio",))
    assert tree.find("/arm-io/sdio") is None
    assert sdio not in parent.children
    with pytest.raises(kb.KernelBootError):
        kb.drop_devicetree_nodes(tree, ("/arm-io/no-such-node",))
    with pytest.raises(kb.KernelBootError):
        kb.drop_devicetree_nodes(tree, ("/",))


def test_default_config_keeps_every_node() -> None:
    tree = _bundle_tree(kb.build_bundle(_kernel(), _tree()))
    assert tree.find("/arm-io/sdio") is not None


@pytest.mark.skipif(not (REAL_KERNEL.exists() and REAL_DT.exists()), reason="firmware not extracted")
def test_real_bundle_without_absent_hardware() -> None:
    kernel = macho.MachO.parse(REAL_KERNEL.read_bytes())
    full = dt.parse(REAL_DT.read_bytes())
    for path in IPHONE4.absent_hardware:
        assert full.find(path) is not None, path
    bundle = kb.build_bundle(kernel, dt.parse(REAL_DT.read_bytes()), kb.BootConfig(drop_nodes=IPHONE4.absent_hardware))
    tree = _bundle_tree(bundle)
    for path in IPHONE4.absent_hardware:
        assert tree.find(path) is None, path
    # sound, the wi-fi chip and the flash stay
    for path in ("/arm-io/i2c0/audio0", "/arm-io/i2s0/audio0", "/arm-io/i2s1/audio1", "/arm-io/i2s2/highland-park",
                 "/arm-io/sdio", "/arm-io/flash-controller0/disk", "/arm-io/uart3"):
        assert tree.find(path) is not None, path


def test_with_boot_arg_adds_replaces_and_removes() -> None:
    bundle = kb.build_bundle(_kernel(), _tree())
    index, line = kb.command_line_of(bundle)
    assert line == kb.DEFAULT_COMMAND_LINE
    located = kb.with_boot_arg(bundle, "fs_location", "1.000000,2.000000")
    assert kb.command_line_of(located) == (index, line + " fs_location=1.000000,2.000000")
    moved = kb.with_boot_arg(located, "fs_location", "3.5,-4.5")
    assert kb.command_line_of(moved)[1] == line + " fs_location=3.5,-4.5"
    assert kb.command_line_of(kb.with_boot_arg(moved, "fs_location", None))[1] == line
    # only boot_args changes; the original bundle is left alone and everything else matches byte for byte
    assert kb.command_line_of(bundle)[1] == line
    for i, (a, b) in enumerate(zip(bundle.segments, moved.segments)):
        assert a.phys == b.phys and len(a.data) == len(b.data)
        if i != index:
            assert a.data == b.data
    assert kb.Bundle.parse(moved.serialize()).segments[index].data == moved.segments[index].data
    # the words around the command line keep their values
    old, new = bundle.segments[index].data, moved.segments[index].data
    assert old[:kb.COMMAND_LINE_OFFSET] == new[:kb.COMMAND_LINE_OFFSET]
    assert old[kb.COMMAND_LINE_OFFSET + kb.COMMAND_LINE_BYTES:] == new[kb.COMMAND_LINE_OFFSET + kb.COMMAND_LINE_BYTES:]


def test_with_boot_arg_errors() -> None:
    bundle = kb.build_bundle(_kernel(), _tree())
    for key in ("", "a=b", "a b"):
        with pytest.raises(kb.KernelBootError, match="name"):
            kb.with_boot_arg(bundle, key, "1")
    for value in ("a b", "x\x00", "é"):
        with pytest.raises(kb.KernelBootError, match="cannot hold"):
            kb.with_boot_arg(bundle, "k", value)
    with pytest.raises(kb.KernelBootError, match="too long"):
        kb.with_boot_arg(bundle, "k", "x" * 200)
    with pytest.raises(kb.KernelBootError, match="boot_args"):
        kb.with_boot_arg(kb.Bundle(1, 2, [kb.BundleSegment(3, b"x")]), "k", "1")


@pytest.mark.parametrize("virtual", [True, False])
def test_white_boot_changes_only_the_policy_and_the_logo(virtual: bool) -> None:
    tree = _tree()
    _node("product", tree, **{"device-color-policy": bytes(4), "product-name": b"iPhone 5\x00"})
    logo = bytes((10, 20, 30, 0, 0, 0, 0, 0))
    bundle = kb.build_bundle(_kernel(), tree, kb.BootConfig(logo=logo, pointers_virtual=virtual))
    white = kb.with_white_boot(bundle, MEM)
    changed = [(a, b) for a, b in zip(bundle.segments, white.segments, strict=True) if a != b]
    assert len(changed) == 2 and all(a.phys == b.phys and len(a.data) == len(b.data) for a, b in changed)
    root = dt.parse(changed[0][1].data)
    product = root.find("/product")
    assert product is not None and product.props["device-color-policy"] == struct.pack("<I", 1)
    product.props["device-color-policy"] = bytes(4)
    assert dt.serialize(root) == changed[0][0].data
    assert changed[1][1].data == bytes((245, 235, 225, 0, 255, 255, 255, 0))


def test_white_boot_needs_the_policy_and_a_tree() -> None:
    with pytest.raises(kb.KernelBootError, match="/product"):
        kb.with_white_boot(kb.build_bundle(_kernel(), _tree()), MEM)
    bundle = kb.build_bundle(_kernel(), _tree())
    args = [s for s in bundle.segments if s.phys == bundle.r0]
    with pytest.raises(kb.KernelBootError, match="device tree segment"):
        kb.with_white_boot(kb.Bundle(bundle.entry, bundle.r0, args), MEM)
