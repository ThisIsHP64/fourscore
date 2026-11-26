from __future__ import annotations

import struct
from pathlib import Path

import pytest

from conftest import FIRMWARE
from fourscore_tools import hfsplus, hfsplus_writer as hw

ROOTFS = FIRMWARE / "rootfs" / "rootfs.hfs"
MIB = 1 << 20


def _build(tmp_path: Path, builder: hw.VolumeBuilder) -> Path:
    path = tmp_path / "vol.img"
    builder.build().write(path)
    return path


def _sample() -> hw.VolumeBuilder:
    b = hw.VolumeBuilder(64 * MIB, "Data")
    b.add_dir("/mobile", 0o755, 501, 501)
    b.add_dir("/mobile/Library", 0o700, 501, 501)
    b.add_file("/mobile/.forward", b"", 0o444, 501, 501)
    b.add_file("/mobile/notes.txt", b"hello world\n" * 1000, 0o640, 501, 20)
    b.add_symlink("/mobile/link", "Library/../notes.txt", 501, 501)
    b.add_dir("/tmp", 0o1777)
    return b


def test_round_trip_through_the_reader(tmp_path: Path) -> None:
    path = _build(tmp_path, _sample())
    with hfsplus.Volume(str(path)) as vol:
        assert vol.case_sensitive and vol.block_size == hw.BLOCK_BYTES
        root = vol.resolve("/")
        assert {e.name for e in vol.listdir(root)} == {"mobile", "tmp"}
        mobile = vol.resolve("/mobile")
        assert (mobile.mode, mobile.uid, mobile.gid) == (0o040755, 501, 501)
        assert vol.resolve("/tmp").mode == 0o041777
        notes = vol.resolve("/mobile/notes.txt")
        assert vol.read_file(notes) == b"hello world\n" * 1000
        assert (notes.mode, notes.uid, notes.gid) == (0o100640, 501, 20)
        assert vol.read_file(vol.resolve("/mobile/.forward")) == b""
        link = vol.resolve("/mobile/link")
        assert link.is_symlink and vol.read_file(link) == b"Library/../notes.txt"
        assert [p for p, _ in vol.walk(root)] == [
            "/mobile", "/mobile/.forward", "/mobile/Library", "/mobile/link", "/mobile/notes.txt",
            "/tmp"]


def test_names_are_case_sensitive_and_unicode(tmp_path: Path) -> None:
    b = hw.VolumeBuilder(16 * MIB)
    b.add_file("/Readme", b"upper")
    b.add_file("/readme", b"lower")
    b.add_file("/café", b"accent")
    path = _build(tmp_path, b)
    with hfsplus.Volume(str(path)) as vol:
        assert vol.read_file(vol.resolve("/Readme")) == b"upper"
        assert vol.read_file(vol.resolve("/readme")) == b"lower"
        assert vol.read_file(vol.resolve("/café")) == b"accent"


def test_header_counts_and_alternate_header(tmp_path: Path) -> None:
    path = _build(tmp_path, _sample())
    raw = path.read_bytes()
    primary = raw[1024:1536]
    assert raw[len(raw) - 1024:len(raw) - 512] == primary
    assert primary[:2] == b"HX"
    files, = struct.unpack_from(">I", primary, 32)
    folders, block, total, free, next_alloc = struct.unpack_from(">IIIII", primary, 36)
    assert (files, folders, block) == (3, 3, 4096)
    assert total * block == len(raw)
    assert struct.unpack_from(">I", primary, 64)[0] == 16 + 6
    # the allocation bitmap agrees with the free block count and marks the last block used
    alloc = hfsplus._parse_fork(primary, 112)
    bitmap = raw[alloc.extents[0].start * block:][:alloc.size]
    used = sum(bin(byte).count("1") for byte in bitmap)
    assert used == total - free
    assert bitmap[(total - 1) // 8] & (0x80 >> ((total - 1) % 8))
    assert not bitmap[next_alloc // 8] & (0x80 >> (next_alloc % 8))


def _catalog_nodes(raw: bytes) -> list[bytes]:
    header = raw[1024:1536]
    fork = hfsplus._parse_fork(header, 272)
    start = fork.extents[0].start * hw.BLOCK_BYTES
    return [raw[start + i * hw.NODE_BYTES:start + (i + 1) * hw.NODE_BYTES]
            for i in range(fork.size // hw.NODE_BYTES)]


def _records(node: bytes) -> list[bytes]:
    count = struct.unpack_from(">H", node, 10)[0]
    offs = [struct.unpack_from(">H", node, len(node) - 2 * (i + 1))[0] for i in range(count + 1)]
    assert offs == sorted(offs) and all(o % 2 == 0 for o in offs)
    assert offs[0] == 14 and offs[-1] <= len(node) - 2 * (count + 1)
    return [node[offs[i]:offs[i + 1]] for i in range(count)]


def test_catalog_btree_invariants(tmp_path: Path) -> None:
    # enough entries to force several leaves and an index level above them
    b = hw.VolumeBuilder(64 * MIB)
    b.add_dir("/many", 0o755)
    for i in range(400):
        b.add_file(f"/many/file-{i:04d}-" + "x" * 80, b"d" * (i % 7))
    raw = _build(tmp_path, b).read_bytes()
    nodes = _catalog_nodes(raw)
    head = nodes[0]
    depth, root, leaf_records, first, last = struct.unpack_from(">HIIII", head, 14)
    total, free = struct.unpack_from(">II", head, 14 + 22)
    # 401 items plus the root, each with a record and a thread record
    assert depth >= 2 and leaf_records == 2 * 402
    # walk the leaf chain: strictly increasing keys, counts agree with the header
    keys: list[tuple[int, bytes]] = []
    idx = first
    seen = 0
    while idx:
        node = nodes[idx]
        assert struct.unpack_from(">b", node, 8)[0] == -1
        for rec in _records(node):
            key_len = struct.unpack_from(">H", rec, 0)[0]
            parent, nlen = struct.unpack_from(">IH", rec, 2)
            keys.append((parent, rec[8:8 + 2 * nlen]))
            assert key_len == 6 + 2 * nlen
            seen += 1
        if idx == last:
            break
        idx = struct.unpack_from(">I", node, 0)[0]
    assert seen == leaf_records
    assert keys == sorted(keys) and len(set(keys)) == len(keys)
    # every node reachable from the root counts as used, the rest are free
    used_bits = sum(bin(byte).count("1") for byte in head[hw.MAP_OFFSET:hw.MAP_OFFSET + (total + 7) // 8])
    assert used_bits == total - free
    assert struct.unpack_from(">b", nodes[root], 8)[0] == 0
    # index records point at children whose first key equals the index key
    for rec in _records(nodes[root]):
        key_len = struct.unpack_from(">H", rec, 0)[0]
        child = struct.unpack_from(">I", rec, len(rec) - 4)[0]
        assert _records(nodes[child])[0][:2 + key_len] == rec[:2 + key_len]


def test_file_data_blocks_do_not_overlap_metadata(tmp_path: Path) -> None:
    b = hw.VolumeBuilder(16 * MIB)
    payloads = {f"/f{i}": bytes([i + 1]) * (4096 * (i + 1) + 5) for i in range(5)}
    for name, data in payloads.items():
        b.add_file(name, data)
    image = _build(tmp_path, b)
    with hfsplus.Volume(str(image)) as vol:
        extents = []
        for p, data in payloads.items():
            entry = vol.resolve(p)
            assert entry.data is not None and entry.data.size == len(data)
            assert vol.read_file(entry) == data
            extents.append(entry.data.extents[0])
        spans = sorted((e.start, e.start + e.count) for e in extents)
        assert all(a[1] <= b2[0] for a, b2 in zip(spans, spans[1:]))


def test_rejects_bad_input() -> None:
    with pytest.raises(hw.HfsWriteError):
        hw.VolumeBuilder(1000)
    b = hw.VolumeBuilder(4 * MIB)
    with pytest.raises(hw.HfsWriteError):
        b.add_file("/missing/file")
    b.add_dir("/d")
    with pytest.raises(hw.HfsWriteError):
        b.add_dir("/d")
    with pytest.raises(hw.HfsWriteError):
        b.add_file("/", b"")
    with pytest.raises(hw.HfsWriteError):
        b.add_file("/" + "n" * 300)
    with pytest.raises(hw.HfsWriteError):
        b.add_symlink("/l", "")
    b.add_file("/huge", bytes(5 * MIB))
    with pytest.raises(hw.HfsWriteError):
        b.build()


def test_var_template_copy(tmp_path: Path) -> None:
    if not ROOTFS.is_file():
        pytest.skip("firmware/rootfs/rootfs.hfs not present")
    builder = hw.VolumeBuilder(64 * MIB)
    with hfsplus.Volume(str(ROOTFS)) as src:
        hw.populate_from_template(builder, src, "/private/var")
        expected = {path: (e.mode, e.uid, e.gid, e.is_dir) for path, e in src.walk(src.resolve("/private/var"))}
        localtime = src.read_file(src.resolve("/private/var/db/timezone/localtime"))
        var_mode = src.resolve("/private/var").mode
    path = _build(tmp_path, builder)
    with hfsplus.Volume(str(path)) as vol:
        got = {p: (e.mode, e.uid, e.gid, e.is_dir) for p, e in vol.walk(vol.resolve("/"))}
        assert got == expected and len(got) == 56
        assert vol.read_file(vol.resolve("/db/timezone/localtime")) == localtime
        assert vol.resolve("/mobile").uid == 501
        root = vol.lookup(hw.ROOT_PARENT_CNID, "Data")
        assert root is not None and root.mode == var_mode


# the journal header of the 5.1.1 root filesystem, copied so the checksum is checked against apple's
APPLE_JOURNAL_HEADER = bytes.fromhex(
    "784c4e4a7856341200125b000000000000125b0000000000000080000000000000800000b3d10d0f00020000")


def test_journal_checksum_matches_apple() -> None:
    stored = struct.unpack_from("<I", APPLE_JOURNAL_HEADER, 36)[0]
    zeroed = APPLE_JOURNAL_HEADER[:36] + bytes(4) + APPLE_JOURNAL_HEADER[40:]
    assert hw.journal_checksum(zeroed) == stored


def test_journaled_volume_layout(tmp_path: Path) -> None:
    journaled = hw.VolumeBuilder(64 * MIB, "Data", journal_bytes=hw.DEFAULT_JOURNAL_BYTES)
    for path in ("/mobile", "/mobile/Library", "/tmp"):
        journaled.add_dir(path)
    journaled.add_file("/mobile/notes.txt", b"hello world\n" * 1000)
    path = _build(tmp_path, journaled)
    raw = path.read_bytes()
    attrs, version, info_block = struct.unpack_from(">I4sI", raw, hw.HEADER_OFFSET + 4)
    assert attrs & hw.VOL_ATTR_JOURNALED and attrs & hw.VOL_ATTR_UNMOUNTED and version == b"HFSJ"
    with hfsplus.Volume(str(path)) as vol:
        journal = vol.lookup(hw.ROOT_CNID, ".journal")
        info = vol.lookup(hw.ROOT_CNID, ".journal_info_block")
        assert journal is not None and info is not None
        assert (journal.cnid, info.cnid) == (16, 17) and journal.mode == hw.S_IFREG
        assert info.data.extents[0].start == info_block and info.data.size == hw.BLOCK_BYTES
        assert journal.data.size == hw.DEFAULT_JOURNAL_BYTES
        jstart = journal.data.extents[0].start
        notes = vol.resolve("/mobile/notes.txt")
        # file data must not land inside the journal
        assert notes.data.extents[0].start >= jstart + journal.data.extents[0].count
        assert vol.read_file(notes) == b"hello world\n" * 1000
    jib = raw[info_block * hw.BLOCK_BYTES:]
    flags = struct.unpack_from(">I", jib, 0)[0]
    offset, size = struct.unpack_from(">QQ", jib, 36)
    assert flags == hw.JOURNAL_INFO_IN_FS and offset == jstart * hw.BLOCK_BYTES and size == hw.DEFAULT_JOURNAL_BYTES
    magic, endian, start, end, jsize, blhdr, cksum, jhdr = struct.unpack_from("<IIQQQIII", raw, offset)
    assert (magic, endian, jsize, blhdr, jhdr) == (hw.JOURNAL_MAGIC, hw.JOURNAL_ENDIAN, size, 0x8000, 512)
    assert start == end == 512
    header = bytearray(raw[offset:offset + 44])
    header[36:40] = bytes(4)
    assert hw.journal_checksum(bytes(header)) == cksum
    # every journal block is marked allocated in the bitmap
    bitmap = raw[hw.BLOCK_BYTES:2 * hw.BLOCK_BYTES]
    for block in range(info_block, jstart + size // hw.BLOCK_BYTES):
        assert bitmap[block // 8] & (0x80 >> (block % 8))


def test_journal_size_validation() -> None:
    with pytest.raises(hw.HfsWriteError, match="journal size"):
        hw.VolumeBuilder(64 * MIB, journal_bytes=4096)
    with pytest.raises(hw.HfsWriteError, match="journal size"):
        hw.VolumeBuilder(64 * MIB, journal_bytes=(1 << 20) + 1)


def test_device_block_size_round_trip(tmp_path: Path) -> None:
    bb = hw.DEVICE_BLOCK_BYTES
    b = hw.VolumeBuilder(64 * MIB, "Data", journal_bytes=hw.DEFAULT_JOURNAL_BYTES, block_bytes=bb)
    b.add_dir("/mobile", 0o755, 501, 501)
    b.add_file("/mobile/notes.txt", b"hello world\n" * 3000, 0o640, 501, 20)
    for i in range(400):
        b.add_file(f"/mobile/f{i:03d}", bytes([i % 256]) * (i + 1))
    path = _build(tmp_path, b)
    raw = path.read_bytes()
    assert struct.unpack_from(">I", raw, hw.HEADER_OFFSET + 40)[0] == bb
    with hfsplus.Volume(str(path)) as vol:
        assert vol.block_size == bb
        assert vol.read_file(vol.resolve("/mobile/notes.txt")) == b"hello world\n" * 3000
        assert vol.read_file(vol.resolve("/mobile/f399")) == bytes([399 % 256]) * 400
        journal = vol.lookup(hw.ROOT_CNID, ".journal")
        assert journal is not None and journal.data.size == hw.DEFAULT_JOURNAL_BYTES
    # every b-tree node is one block, as on apple's volumes
    for fork_off in (192, 272):
        start = struct.unpack_from(">I", raw, hw.HEADER_OFFSET + fork_off + 16)[0]
        node_size = struct.unpack_from(">H", raw, start * bb + 14 + 18)[0]
        assert node_size == bb


def test_block_size_validation() -> None:
    with pytest.raises(hw.HfsWriteError, match="block size"):
        hw.VolumeBuilder(64 * MIB, block_bytes=6144)
    with pytest.raises(hw.HfsWriteError, match="multiple of the block size"):
        hw.VolumeBuilder(64 * MIB + 4096, block_bytes=8192)
