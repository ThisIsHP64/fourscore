from __future__ import annotations

import dataclasses
import hashlib
import plistlib
import shutil
import struct
from collections.abc import Iterator
from pathlib import Path

import pytest

from fourscore_tools import devicetree, dyldcache, hfsplus, hfsplus_patch, kernelboot, launch, macho, setup
from fourscore_tools.cli import build_parser
from fourscore_tools.devicetree import DtNode
from fourscore_tools.devices import DEVICES, IPHONE4, IPHONE5, Device, Memory, TreeValue


def test_memory_layout_is_derived_from_the_top_of_dram() -> None:
    mem = Memory(virt_base=0x80000000, phys_base=0x40000000, dram_size=0x1000000, vram_size=0x200000,
                 pram_size=0x100000, reserved_top=0x400000)
    assert mem.usable_size == 0xC00000
    assert mem.vram_base == 0x40C00000 and mem.pram_base == 0x40E00000


@pytest.mark.parametrize("device", DEVICES.values(), ids=DEVICES)
def test_reserved_area_fits_in_dram(device: Device) -> None:
    mem = device.memory
    assert mem.pram_base + mem.pram_size <= mem.phys_base + mem.dram_size
    assert device.panel.row_bytes * device.panel.height <= mem.vram_size


@pytest.mark.parametrize("device", DEVICES.values(), ids=DEVICES)
def test_tree_values_name_each_property_once(device: Device) -> None:
    names = [(v.path, v.name) for v in device.tree_values]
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


def test_jailbroken_iphone5_kernel_has_only_the_patches_it_needs() -> None:
    flags = [*IPHONE5.kernel_patches, *IPHONE5.jailbreak_kernel_patches]
    args = build_parser().parse_args(["kernel-patch", "--kernel", "k", "--out", "o", *flags])
    # without these the phone restarts at boot, and safari and mail cannot load tweaks
    assert args.root_remount_rw and args.ios7_sandbox_allow_all
    assert IPHONE5.jailbreak_kernel_patches == ("--ios7-sandbox-allow-all", "--root-remount-rw")


def _value(device: Device, path: str, name: str) -> bytes | int | str:
    return next(v.value for v in device.tree_values if (v.path, v.name) == (path, name))


@pytest.mark.parametrize("device", DEVICES.values(), ids=DEVICES)
def test_panel_driver_finds_an_id(device: Device) -> None:
    # the kernel's panel driver refuses to start on zero, and then nothing ever reaches the screen
    assert _value(device, "/arm-io/mipi-dsim/lcd", "lcd-panel-id") != 0


def test_iphone5_speeds_match_the_nominal_and_boost_periods() -> None:
    # nominal-performance1 and boost-performance1 come filled in the shipped tree
    states = _value(IPHONE5, "/arm-io/pmgr", "voltage-states1")
    assert isinstance(states, bytes)
    assert struct.unpack_from("<8I", states)[4::2] == (0xE7E2, 0xC587)


N42 = Path(__file__).resolve().parents[2] / "firmware/n42/decrypted"
IPHONE5_ROOTFS = N42.parent / "rootfs" / "rootfs.hfs"


def test_iphone5_flash_geometry_is_consistent() -> None:
    def word(name: str) -> int:
        value = _value(IPHONE5, "/arm-io/flash-controller0/disk", name)
        assert isinstance(value, int)
        return value

    assert word("#ce") == word("ce-bitmap").bit_count() == word("#databus")
    assert word("#ce-blocks") == word("caus-ce") * word("blocks-cau")
    assert word("blocks-cau") <= 1 << word("block-bits")
    assert word("#block-pages") == word("mlc-pages") == 1 << word("page-bits") == 2 * word("slc-pages")
    pages = word("#page-bytes") // word("logical-page-size")
    assert word("#spare-bytes") == pages * word("meta-per-logical-page")


@pytest.mark.skipif(not (N42 / IPHONE5.firmware.kernel_name).is_file(), reason="needs the decrypted iphone 5 firmware")
def test_real_iphone5_bundle() -> None:
    kernel = macho.MachO.parse((N42 / IPHONE5.firmware.kernel_name).read_bytes())
    tree = devicetree.parse((N42 / IPHONE5.firmware.devicetree_name).read_bytes())
    seed = bytes(range(64))
    bundle = kernelboot.build_bundle(kernel, tree, kernelboot.BootConfig(device=IPHONE5, random_seed=seed))
    assert bundle.entry == 0x8001E084 and bundle.r0 > 0x80EF8000
    chosen = tree.find("/chosen")
    assert chosen is not None and chosen.props["random-seed"] == seed
    assert chosen.props["nvram-proxy-data"] == kernelboot.empty_nvram(0x2000)


@pytest.mark.skipif(not (N42 / IPHONE5.firmware.devicetree_name).is_file(),
                    reason="needs the decrypted iphone 5 firmware")
def test_iphone5_spi_clocks_run() -> None:
    # the spi driver quits when a clock its port names is zero, and touch goes with it
    tree = devicetree.parse((N42 / IPHONE5.firmware.devicetree_name).read_bytes())
    table = _value(IPHONE5, "/arm-io", "clock-frequencies")
    assert isinstance(table, bytes)
    clocks = struct.unpack(f"<{len(table) // 4}I", table)
    for path in ("/arm-io/spi1", "/arm-io/spi3"):
        port = tree.find(path)
        assert port is not None
        ids = port.u32s("clock-ids")
        assert ids and all(clocks[n & 0xFF] for n in ids)


@pytest.mark.parametrize("device", DEVICES.values(), ids=DEVICES)
def test_file_patches_replace_as_many_bytes(device: Device) -> None:
    for spec in device.file_patches:
        path, offset, old, new = spec.split(":")
        assert path.startswith("/") and int(offset, 16) > 0
        assert len(bytes.fromhex(old)) == len(bytes.fromhex(new)) > 0


def test_iphone5_activation_patch_removes_one_branch() -> None:
    patches = [p for p in IPHONE5.file_patches if p.startswith("/usr/libexec/lockdownd:")]
    assert len(patches) == 1
    old, new = (int.from_bytes(bytes.fromhex(h), "little") for h in patches[0].split(":")[2:])
    # a two byte conditional branch becomes a nop, so the code after it still starts where it did
    assert old >> 12 == 0xD and new == 0xBF00


@pytest.mark.skipif(not IPHONE5_ROOTFS.is_file(), reason="needs the decrypted iphone 5 root filesystem")
def test_iphone5_takes_the_location_helper(tmp_path: Path) -> None:
    copy = tmp_path / "rootfs.hfs"
    shutil.copyfile(IPHONE5_ROOTFS, copy)
    try:
        job = hfsplus_patch.set_boot_job(str(copy), [setup.LOCATION_HELPER_GUEST])
        with hfsplus.Volume(str(copy)) as vol:
            def plist(label: str) -> object:
                return plistlib.loads(vol.read_file(vol.resolve(hfsplus_patch.daemon_job_path(label), True)))
            assert plist(hfsplus_patch.BOOT_JOB_LABEL) == job
            daemon = plist("com.apple.locationd")
    finally:
        # pytest keeps old folders, and this file is 1.7 gb
        copy.unlink(missing_ok=True)
    assert isinstance(daemon, dict) and "com.apple.locationd.simulation" in daemon["MachServices"]


def _load_commands(blob: bytes | bytearray, kind: int) -> Iterator[int]:
    """offsets of the load commands of one kind in a thin 32 bit mach-o."""
    at = 28
    for _ in range(struct.unpack_from("<I", blob, 16)[0]):
        command, size = struct.unpack_from("<2I", blob, at)
        if command == kind:
            yield at
        at += size


def test_iphone5_push_patch_removes_the_branch_to_the_alert() -> None:
    patches = [p for p in IPHONE5.file_patches if "/SpringBoard:" in p]
    assert len(patches) == 2
    old, new = (int.from_bytes(bytes.fromhex(h), "little") for h in patches[0].split(":")[2:])
    # the conditional branch taken when the push connection has no identity becomes a nop
    assert old >> 8 == 0xD0 and new == 0xBF00


@pytest.mark.skipif(not IPHONE5_ROOTFS.is_file(), reason="needs the decrypted iphone 5 root filesystem")
def test_iphone5_patched_springboard_matches_its_code_signature() -> None:
    patches = [hfsplus_patch.parse_file_patch(p) for p in IPHONE5.file_patches if "/SpringBoard:" in p]
    with hfsplus.Volume(str(IPHONE5_ROOTFS)) as vol:
        blob = bytearray(vol.read_file(vol.resolve(patches[0][0])))
    for _, offset, old, new in patches:
        assert blob[offset:offset + len(old)] == old
        blob[offset:offset + len(new)] = new
    signature = next(struct.unpack_from("<I", blob, at + 8)[0] for at in _load_commands(blob, 0x1D))
    # the code directory is the first blob of the signature
    directory = signature + struct.unpack_from(">I", blob, signature + 16)[0]
    magic, hashes, slots, code_limit = (struct.unpack_from(">I", blob, directory + at)[0] for at in (0, 16, 28, 32))
    assert magic == 0xFADE0C02 and blob[directory + 36:directory + 40] == bytes([20, 1, 0, 12])
    for page in range(slots):
        digest = hashlib.sha1(blob[page * 4096:min((page + 1) * 4096, code_limit)]).digest()
        assert digest == blob[directory + hashes + 20 * page:directory + hashes + 20 * (page + 1)], hex(page)


def test_iphone5_does_not_run_the_bluetooth_proxy() -> None:
    # it crashes at every start without bluetooth, and no other phone here has the service
    assert "/arm-io/uart3/bluetooth" in IPHONE5.absent_hardware
    # its client crashes in turn when only the proxy is off
    assert {"com.apple.wirelessproxd", "com.apple.touchsetupd"} <= set(IPHONE5.disabled_daemons)
    assert "com.apple.wirelessproxd" not in IPHONE4.disabled_daemons


def test_iphone5_registration_patch_answers_not_registered() -> None:
    capstone = pytest.importorskip("capstone")
    md = capstone.Cs(capstone.CS_ARCH_ARM, capstone.CS_MODE_THUMB)
    seen = {}
    for patch in IPHONE5.file_patches:
        path, offset, _, new = patch.split(":")
        if path.endswith("/CommCenterClassic"):
            code = bytes.fromhex(new).rstrip(b"\0")
            # the text segment starts at 0x1000, the file at 0
            for at, _, name, args in md.disasm_lite(code, int(offset, 16) + 0x1000):
                seen[at] = f"{name} {args}".strip()
    assert seen == {
        0x76D8E: "nop", 0x76D90: "nop", 0x76D9A: "str r5, [sp, #0x34]", 0x76D9C: "b.w #0x7709c",
        0x770BC: "movs r5, #1", 0x770BE: "b #0x770ca", 0x77160: "b.w #0x79584",
    }


def test_iphone5_keeps_the_node_that_marks_a_phone() -> None:
    # MobileGestalt answers HasBaseband from this node, and CoreTelephony asks CommCenter nothing without it
    assert "/baseband" not in IPHONE5.absent_hardware


def test_iphone5_keeps_the_port_its_modem_driver_waits_for() -> None:
    # without it, powering off ends in a kernel panic
    assert "/arm-io/usb-complex/usb-ehci/hsic-baseband" not in IPHONE5.absent_hardware


@pytest.mark.parametrize("device", DEVICES.values(), ids=DEVICES)
def test_removed_services_and_settings_parse(device: Device) -> None:
    assert device.disabled_daemons and device.removed_settings
    for label in device.disabled_daemons:
        hfsplus_patch.daemon_job_path(label)
    for spec in device.removed_settings:
        hfsplus_patch.parse_setting(spec)


@pytest.mark.parametrize("device", DEVICES.values(), ids=DEVICES)
def test_job_programs_parse(device: Device) -> None:
    for spec in device.job_programs:
        hfsplus_patch.parse_job_program(spec)


def test_empty_nvram_partitions_cover_the_image() -> None:
    image = kernelboot.empty_nvram(0x2000)
    offset, names = 0, []
    while offset < len(image):
        blocks = int.from_bytes(image[offset + 2:offset + 4], "little")
        assert blocks
        # the checksum folds the carry of every other header byte back in, as the kernel computes it
        total = 0
        for index, value in enumerate(image[offset:offset + 16]):
            if index != 1:
                total += value
                total = (total & 0xFF) + (total >> 8)
        assert image[offset + 1] == total
        names.append(image[offset + 4:offset + 16].rstrip(b"\0"))
        offset += blocks * 16
    assert offset == len(image) == 0x2000
    assert names == [b"common", b"w" * 12]


@pytest.mark.parametrize("size", [0, 0x800, 0x2008])
def test_empty_nvram_refuses_bad_sizes(size: int) -> None:
    with pytest.raises(kernelboot.KernelBootError):
        kernelboot.empty_nvram(size)


def test_random_seed_must_fill_the_property() -> None:
    root = DtNode(props={"name": b"chosen\x00", "random-seed": bytes(64)})
    with pytest.raises(kernelboot.KernelBootError):
        kernelboot._set(root, "random-seed", bytes(8))


def test_iphone5_names_its_model() -> None:
    # MobileGestalt compares all 20 bytes with the digests it knows, and the audio server records nothing without a match
    product_id = _value(DEVICES["iphone5"], "/product", "product-id")
    assert isinstance(product_id, bytes) and len(product_id) == 20
    assert any(product_id)


SHARED_CACHE = Path(__file__).resolve().parents[2] / "firmware/n42/cache_armv7s"


@pytest.mark.skipif(not SHARED_CACHE.exists(), reason="needs the iPhone 5's shared cache")
def test_shared_cache_patches_keep_the_page_hash_right() -> None:
    patches = [p.split(":") for p in IPHONE5.file_patches if p.startswith(dyldcache.ROOTFS_CACHE_PATH)]
    (at, old, new), (slot, old_hash, new_hash) = (p[1:] for p in patches)
    with SHARED_CACHE.open("rb") as f:
        f.seek(int(at, 16) & ~0xFFF)
        page = bytearray(f.read(0x1000))
        f.seek(int(slot, 16))
        assert f.read(20).hex() == old_hash == hashlib.sha1(page).hexdigest()
    start = int(at, 16) & 0xFFF
    assert page[start:start + 4].hex() == old
    page[start:start + 4] = bytes.fromhex(new)
    assert hashlib.sha1(page).hexdigest() == new_hash
