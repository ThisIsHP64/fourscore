from __future__ import annotations

import struct
import zlib

import pytest

from conftest import FIRMWARE
from fourscore_tools import hfsplus

ROOTFS = FIRMWARE / "rootfs" / "rootfs.hfs"
MACHO_ARM_LE = bytes.fromhex("cefaedfe")


@pytest.fixture(scope="module")
def volume():
    # the extracted rootfs is user supplied firmware, so these tests only run locally
    if not ROOTFS.is_file():
        pytest.skip("firmware/rootfs/rootfs.hfs not present")
    with hfsplus.Volume(str(ROOTFS)) as vol:
        yield vol


def test_rejects_non_hfs_image(tmp_path):
    bad = tmp_path / "bad.img"
    bad.write_bytes(bytes(4096))
    with pytest.raises(hfsplus.HfsError):
        hfsplus.Volume(str(bad))


def test_root_listing_has_system_folders(volume):
    names = {e.name for e in volume.listdir(volume.resolve("/"))}
    assert {"System", "sbin", "private", "etc"} <= names


def test_missing_path_raises(volume):
    with pytest.raises(hfsplus.HfsError):
        volume.resolve("/no/such/file")


def test_symlinks_resolve_in_the_middle_of_a_path(volume):
    # /etc is a symlink to private/etc
    entry = volume.resolve("/etc/fstab", follow_final_symlink=True)
    assert not entry.is_dir and entry.name == "fstab"


def test_inline_decmpfs_file_is_inflated(volume):
    text = volume.read_file(volume.resolve("/etc/fstab", True)).decode()
    assert text.startswith("/dev/disk0s1 / hfs")


def test_resource_fork_decmpfs_binary_is_inflated(volume):
    data = volume.read_file(volume.resolve("/sbin/launchd"))
    assert data[:4] == MACHO_ARM_LE
    assert b"Running fsck on the boot volume" in data or b"launchd" in data


def test_var_template_exists(volume):
    var = volume.resolve("/private/var", follow_final_symlink=True)
    names = {e.name for e in volume.listdir(var)}
    assert {"mobile", "root", "log", "tmp"} <= names


def test_decmpfs_inline_raw_marker_and_zlib_paths():
    # exercises the two inline encodings without needing a volume
    vol = hfsplus.Volume.__new__(hfsplus.Volume)
    entry = hfsplus.Entry(1, "x", False, 99, 0o100644, None, None)
    payload = b"hello world" * 3
    zlib_attr = struct.pack("<IIQ", hfsplus.DECMPFS_MAGIC, hfsplus.DECMPFS_ZLIB_INLINE, len(payload)) + zlib.compress(payload)
    assert vol._read_decmpfs(entry, zlib_attr, hfsplus.DECMPFS_ZLIB_INLINE, len(payload)) == payload
    raw_attr = struct.pack("<IIQ", hfsplus.DECMPFS_MAGIC, hfsplus.DECMPFS_ZLIB_INLINE, len(payload)) + b"\x0f" + payload
    assert vol._read_decmpfs(entry, raw_attr, hfsplus.DECMPFS_ZLIB_INLINE, len(payload)) == payload


def test_unsupported_decmpfs_type_raises():
    vol = hfsplus.Volume.__new__(hfsplus.Volume)
    entry = hfsplus.Entry(1, "x", False, 99, 0o100644, None, None)
    with pytest.raises(hfsplus.HfsError):
        vol._read_decmpfs(entry, b"", 8, 0)
