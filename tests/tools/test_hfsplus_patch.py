from __future__ import annotations

import shutil
import struct
from pathlib import Path

import pytest

from conftest import FIRMWARE
from fourscore_tools import hfsplus, hfsplus_patch as hp

ROOTFS = FIRMWARE / "rootfs" / "rootfs.hfs"
NODE = 512


def _attr_record(cnid: int, value: bytes) -> bytes:
    name = hfsplus.DECMPFS_ATTR.encode("utf-16-be")
    key = struct.pack(">HII", 0, cnid, 0) + struct.pack(">H", len(name) // 2) + name
    rec = struct.pack(">H", len(key)) + key
    rec += b"\0" * (len(rec) & 1)
    rec += struct.pack(">III", hfsplus.ATTR_INLINE, 0, 0) + struct.pack(">I", len(value)) + value
    return rec + b"\0" * (len(rec) & 1)


def _leaf(records: list[bytes]) -> bytes:
    buf = bytearray(NODE)
    struct.pack_into(">IIbBHH", buf, 0, 0, 0, -1, 1, len(records), 0)
    off = hp.NODE_DESC_BYTES
    offs = []
    for rec in records:
        offs.append(off)
        buf[off:off + len(rec)] = rec
        off += len(rec)
    offs.append(off)
    for i, value in enumerate(offs):
        struct.pack_into(">H", buf, NODE - 2 * (i + 1), value)
    return bytes(buf)


def _value_at(node: bytes, index: int) -> bytes:
    count = struct.unpack_from(">H", node, 10)[0]
    offs = [struct.unpack_from(">H", node, NODE - 2 * (i + 1))[0] for i in range(count + 1)]
    rec = node[offs[index]:offs[index + 1]]
    key_end = 2 + struct.unpack_from(">H", rec, 0)[0]
    body = rec[key_end + (key_end & 1):]
    size = struct.unpack_from(">I", body, 12)[0]
    return body[16:16 + size]


def test_rewrite_leaf_grows_and_shifts_neighbours() -> None:
    node = _leaf([_attr_record(10, b"aaaa"), _attr_record(11, b"bbbbb"), _attr_record(12, b"cc")])
    out = hp._rewrite_leaf(node, 1, b"B" * 31)
    assert (_value_at(out, 0), _value_at(out, 1), _value_at(out, 2)) == (b"aaaa", b"B" * 31, b"cc")
    shrunk = hp._rewrite_leaf(out, 1, b"b")
    assert (_value_at(shrunk, 0), _value_at(shrunk, 1), _value_at(shrunk, 2)) == (b"aaaa", b"b", b"cc")
    assert len(out) == NODE and shrunk[:hp.NODE_DESC_BYTES] == node[:hp.NODE_DESC_BYTES]


def test_rewrite_leaf_refuses_to_overflow() -> None:
    node = _leaf([_attr_record(10, b"aaaa"), _attr_record(11, b"bbbb")])
    with pytest.raises(hfsplus.HfsError):
        hp._rewrite_leaf(node, 0, bytes(NODE))


def test_encoded_value_reads_back() -> None:
    vol = hfsplus.Volume.__new__(hfsplus.Volume)
    entry = hfsplus.Entry(1, "x", False, 99, 0o100644, None, None)
    for content in (b"/dev/disk0s1s1 / hfs ro 0 1\n" * 4, b"x", bytes(range(256))):
        attr = hp.encode_decmpfs_inline(content)
        magic, kind, size = struct.unpack_from("<IIQ", attr, 0)
        assert (magic, kind, size) == (hfsplus.DECMPFS_MAGIC, hfsplus.DECMPFS_ZLIB_INLINE, len(content))
        assert vol._read_decmpfs(entry, attr, kind, size) == content


def test_rewrite_fstab_on_the_real_rootfs(tmp_path: Path) -> None:
    if not ROOTFS.is_file():
        pytest.skip("firmware/rootfs/rootfs.hfs not present")
    copy = tmp_path / "rootfs.hfs"
    shutil.copyfile(ROOTFS, copy)
    with hfsplus.Volume(str(copy)) as vol:
        before_launchd = vol.read_file(vol.resolve("/sbin/launchd"))
        before_hosts = vol.read_file(vol.resolve("/etc/hosts", True))
    text = hp.rewrite_fstab(str(copy))
    assert text.splitlines()[0] == "/dev/disk0s1s1 / hfs ro 0 1"
    with hfsplus.Volume(str(copy)) as vol:
        assert vol.read_file(vol.resolve("/etc/fstab", True)).decode() == text
        assert "/dev/disk0s1s2 /private/var hfs rw,nosuid,nodev 0 2" in text
        assert vol.read_file(vol.resolve("/sbin/launchd")) == before_launchd
        assert vol.read_file(vol.resolve("/etc/hosts", True)) == before_hosts
    # a second pass finds nothing to change and leaves the image byte for byte alone
    stamp = copy.read_bytes()[:0x400000]
    assert hp.rewrite_fstab(str(copy)) == text
    assert copy.read_bytes()[:0x400000] == stamp
