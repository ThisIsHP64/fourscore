"""tests for the ram disk root: the trimmed copy, its place in the boot bundle, and its kernel patch."""

from __future__ import annotations

import dataclasses
import struct
from pathlib import Path

import pytest

from fourscore_tools import cli, hfsplus, hfsplus_writer as hw, kernelboot as kb, kernelpatch, macho, ramdisk
from fourscore_tools.cli import build_parser
from fourscore_tools.devices import DEVICES, IPHONE5, Device
from test_kernelboot import MEM, _bundle_tree, _kernel, _tree

N42 = Path(__file__).resolve().parents[2] / "firmware/n42"
KERNEL = N42 / "decrypted" / IPHONE5.firmware.kernel_name
ROOTFS = N42 / "rootfs/rootfs.hfs"
MIB = ramdisk.MIB


def _device(**changes: tuple[str, ...]) -> Device:
    return dataclasses.replace(IPHONE5, **{"ramdisk_empty_folders": ("/Media",), "ramdisk_missing_files": ("/jobs/bad",),
                                           **changes})  # type: ignore[arg-type]


def _source(tmp_path: Path) -> Path:
    b = hw.VolumeBuilder(16 * MIB, "Sys")
    for path in ("/private", "/private/etc", "/Media", "/Media/deep", "/Mediathek", "/jobs", "/App", "/App/en.lproj",
                 "/App/de.lproj"):
        b.add_dir(path)
    b.add_file("/private/etc/fstab", b"/dev/disk0s1 / hfs ro 0 1\n", 0o644)
    for path in ("/Media/song", "/Media/deep/song", "/Mediathek/kept", "/jobs/good", "/jobs/bad", "/App/en.lproj/text",
                 "/App/de.lproj/text"):
        b.add_file(path, path.encode(), 0o600, 501, 501)
    path = tmp_path / "src.hfs"
    b.build().write(path)
    return path


def _build(tmp_path: Path, device: Device, free: int = 2 * MIB) -> tuple[hw.HfsxImage, Path]:
    with hfsplus.Volume(str(_source(tmp_path))) as src:
        image = ramdisk.build(src, device, free)
    out = tmp_path / "ram.hfs"
    image.write(out)
    return image, out


def test_copy_leaves_out_what_the_profile_names(tmp_path: Path) -> None:
    _image, out = _build(tmp_path, _device())
    with hfsplus.Volume(str(out)) as vol:
        paths = {path for path, _entry in vol.walk(vol.root())}
        assert paths == {"/private", "/private/etc", "/private/etc/fstab", "/Media", "/Mediathek", "/Mediathek/kept",
                         "/jobs", "/jobs/good", "/App", "/App/en.lproj", "/App/en.lproj/text"}
        assert vol.volume_name() == "Sys"
        assert vol.read_file(vol.resolve("/private/etc/fstab")) == ramdisk.FSTAB.encode()
        kept = vol.resolve("/Mediathek/kept")
        assert (kept.mode & 0o7777, kept.uid, kept.gid) == (0o600, 501, 501)


def test_volume_has_the_free_space_and_whole_pages(tmp_path: Path) -> None:
    small, _ = _build(tmp_path, _device(), 0)
    large, out = _build(tmp_path, _device(), 8 * MIB)
    assert large.size - small.size == 8 * MIB
    assert large.size % kb.PAGE == 0 and out.stat().st_size == large.size


@pytest.mark.parametrize("changes", [
    {"ramdisk_empty_folders": ("/Nowhere",)},
    {"ramdisk_empty_folders": ("/jobs/good",)},  # a file
    {"ramdisk_missing_files": ("/jobs/typo",)},
])
def test_stale_profile_entries_are_refused(tmp_path: Path, changes: dict[str, tuple[str, ...]]) -> None:
    with pytest.raises(hfsplus.HfsError):
        _build(tmp_path, _device(**changes))


def test_bundle_places_the_ram_disk_below_the_page_tables() -> None:
    image = b"\x5a" * (3 * kb.PAGE)
    bundle = kb.build_bundle(_kernel(), _tree(), kb.BootConfig(ramdisk=image))
    seg = next(s for s in bundle.segments if s.data == image)
    chosen = _bundle_tree(bundle).find("/chosen/memory-map")
    assert chosen is not None
    assert struct.unpack("<II", chosen.props["RAMDisk"]) == (seg.phys, len(image))
    kernel_start, kernel_size = struct.unpack("<II", chosen.props["Kernel"])
    tree_start, _size = struct.unpack("<II", chosen.props["DeviceTree"])
    assert seg.phys % kb.PAGE == 0
    assert kernel_start + kernel_size <= seg.phys and seg.phys + len(image) <= tree_start
    args = next(s.data for s in bundle.segments if s.phys == bundle.r0)
    top = struct.unpack_from("<I", args, 16)[0]
    assert seg.phys + len(image) <= top


def test_bundle_without_a_ram_disk_does_not_mention_one() -> None:
    chosen = _bundle_tree(kb.build_bundle(_kernel(), _tree())).find("/chosen/memory-map")
    assert chosen is not None and "RAMDisk" not in chosen.props


@pytest.mark.parametrize("image", [b"", bytes(kb.PAGE + 1)])
def test_partial_pages_are_refused(image: bytes) -> None:
    with pytest.raises(kb.KernelBootError, match="whole number of pages"):
        kb.build_bundle(_kernel(), _tree(), kb.BootConfig(ramdisk=image))


def test_ram_disk_must_fit() -> None:
    with pytest.raises(kb.KernelBootError, match="does not fit"):
        kb.build_bundle(_kernel(), _tree(), kb.BootConfig(ramdisk=bytes(MEM.usable_size)))


@pytest.mark.parametrize("extra, root", [([], "rd=disk0s1"), (["--ramdisk", "RAM"], "rd=md0"),
                                         (["--ramdisk", "RAM", "--bootargs", "rd=other"], "rd=other")])
def test_kernel_prep_picks_the_root_device(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra: list[str],
                                           root: str) -> None:
    ram = tmp_path / "ram"
    ram.write_bytes(bytes(kb.PAGE))
    blank = tmp_path / "blank"
    blank.write_bytes(b"")
    monkeypatch.setattr(cli.macho.MachO, "parse", lambda _blob: _kernel())
    monkeypatch.setattr(cli.devicetree, "parse", lambda _blob: _tree())
    out = tmp_path / "out"
    args = build_parser().parse_args(["kernel-prep", "--kernel", str(blank), "--devicetree", str(blank), "--out", str(out),
                                      "--keep-all-hardware", *[str(ram) if a == "RAM" else a for a in extra]])
    assert args.func(args) == 0
    _index, line = kb.command_line_of(kb.Bundle.parse(out.read_bytes()))
    assert root in line.split(" ")


def test_profile_flags_exist() -> None:
    for device in DEVICES.values():
        build_parser().parse_args(["kernel-patch", "--kernel", "k", "--out", "o", *device.ramdisk_kernel_patches])


CHECK = kernelpatch.ROOT_REMOUNT_CHECK + kernelpatch.ROOT_REMOUNT_REFUSE


def test_root_remount_patch_only_replaces_the_branch() -> None:
    patched = kernelpatch.patch_root_remount_rw(b"ab" + CHECK + b"cd")
    assert patched == b"ab" + kernelpatch.ROOT_REMOUNT_CHECK + kernelpatch.NOP_W + b"cd"


@pytest.mark.parametrize("kernel", [b"", CHECK * 2])
def test_root_remount_patch_needs_one_match(kernel: bytes) -> None:
    with pytest.raises(kernelpatch.KernelPatchError):
        kernelpatch.patch_root_remount_rw(kernel)


@pytest.mark.skipif(not KERNEL.is_file(), reason="needs the decrypted iphone 5 firmware")
def test_root_remount_patch_on_the_real_kernel() -> None:
    kernel = KERNEL.read_bytes()
    patched = kernelpatch.patch_root_remount_rw(kernel)
    changed = [i for i, (a, b) in enumerate(zip(kernel, patched)) if a != b]
    text = macho.MachO.parse(kernel).segment("__TEXT")
    assert text is not None
    assert {text.vmaddr + i - text.fileoff for i in changed} <= set(range(0x80132EBC, 0x80132EC0))


@pytest.mark.skipif(not ROOTFS.is_file(), reason="needs the extracted iphone 5 root filesystem")
def test_real_profile_paths_exist() -> None:
    with hfsplus.Volume(str(ROOTFS)) as vol:
        assert all(vol.resolve(path).is_dir for path in IPHONE5.ramdisk_empty_folders)
        assert not any(vol.resolve(path).is_dir for path in IPHONE5.ramdisk_missing_files)
