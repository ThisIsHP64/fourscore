"""hfsx volume writer: formats a fresh case sensitive volume and fills it from a template.

this is the offline stand-in for what a real restore does on the device (newfs_hfs, then a
copy of the rootfs var template). the result is a plain, non journaled hfsx volume with
one contiguous extent per file, so every structure can be laid out in a single pass.
output is a list of regions that are written into a sparse file, since a data volume is
mostly free space.
"""

from __future__ import annotations

import os
import struct
import uuid
from dataclasses import dataclass
from pathlib import Path

from . import hfsplus

BLOCK_BYTES = 4096
NODE_BYTES = 4096
HEADER_OFFSET = 1024
VOLUME_HEADER_BYTES = 512
# 2012-05-07, the 5.1.1 release day, keeps images reproducible instead of using the wall clock
HFS_EPOCH_OFFSET = 2082844800
FIXED_TIMESTAMP = 1336348800 + HFS_EPOCH_OFFSET

FIRST_USER_CNID = 16
ROOT_PARENT_CNID = 1
ROOT_CNID = 2

EXTENTS_NODES = 16
CATALOG_MIN_NODES = 256
MAX_NAME_UNITS = 255
MAX_KEY_BYTES_CATALOG = 516
MAX_KEY_BYTES_EXTENTS = 10
KEY_COMPARE_BINARY = 0xBC
ATTR_BIG_KEYS = 0x2
ATTR_VARIABLE_INDEX_KEYS = 0x4

NODE_DESC_BYTES = 14
HEADER_REC_BYTES = 106
USER_REC_BYTES = 128
MAP_OFFSET = NODE_DESC_BYTES + HEADER_REC_BYTES + USER_REC_BYTES
MAP_BITS_MAX = (NODE_BYTES - MAP_OFFSET - 8) * 8

FLAG_FILE_THREAD = 0x0002
FLAG_FOLDER_COUNT = 0x0010
VOL_ATTR_UNMOUNTED = 0x0100
MOUNT_VERSION = b"10.0"
DATA_CLUMP_BYTES = 0x10000

REC_FOLDER_THREAD = 3
REC_FILE_THREAD = 4

S_IFREG = 0o100000
S_IFLNK = 0o120000
S_IFDIR = 0o040000
PERM_MASK = 0o7777


class HfsWriteError(ValueError):
    """raised for names, paths or sizes the writer cannot represent."""


@dataclass
class _Item:
    cnid: int
    parent: int
    name: str
    mode: int
    uid: int
    gid: int
    is_dir: bool
    is_symlink: bool = False
    data: bytes = b""
    valence: int = 0
    subdirs: int = 0
    start_block: int = 0
    blocks: int = 0


@dataclass(frozen=True)
class HfsxImage:
    """a volume as sparse regions: (byte offset, bytes) pairs inside a file of size bytes."""

    size: int
    regions: tuple[tuple[int, bytes], ...]

    def write(self, path: Path) -> None:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_TRUNC, 0o644)
        try:
            os.ftruncate(fd, self.size)
            for offset, blob in self.regions:
                os.pwrite(fd, blob, offset)
        finally:
            os.close(fd)


def _utf16(name: str) -> bytes:
    return name.encode("utf-16-be")


def _check_name(name: str) -> None:
    if not name or "/" in name or name in (".", ".."):
        raise HfsWriteError(f"invalid name {name!r}")
    if len(_utf16(name)) // 2 > MAX_NAME_UNITS:
        raise HfsWriteError(f"name too long: {name!r}")


def _catalog_key(parent: int, name: str) -> bytes:
    units = _utf16(name)
    body = struct.pack(">IH", parent, len(units) // 2) + units
    return struct.pack(">H", len(body)) + body


def _fork(size: int, clump: int, start: int, count: int) -> bytes:
    extents = struct.pack(">II", start, count) if count else bytes(8)
    return struct.pack(">QII", size, clump, count) + extents + bytes(7 * 8)


def _bsd(uid: int, gid: int, mode: int) -> bytes:
    return struct.pack(">IIBBHI", uid, gid, 0, 0, mode, 1)


def _folder_record(item: _Item, when: int) -> bytes:
    head = struct.pack(">hHIIIIIII", 1, FLAG_FOLDER_COUNT, item.valence, item.cnid, when, when, when, when, 0)
    return head + _bsd(item.uid, item.gid, item.mode) + bytes(32) + struct.pack(">II", 0, item.subdirs)


def _file_record(item: _Item, when: int) -> bytes:
    head = struct.pack(">hHIIIIIII", 2, FLAG_FILE_THREAD, 0, item.cnid, when, when, when, when, 0)
    user_info = bytearray(16)
    if item.is_symlink:
        user_info[0:8] = b"slnkrhap"
    size = len(item.data)
    return (head + _bsd(item.uid, item.gid, item.mode) + bytes(user_info) + bytes(16) + bytes(8)
            + _fork(size, 0, item.start_block, item.blocks) + _fork(0, 0, 0, 0))


def _thread_record(kind: int, parent: int, name: str) -> bytes:
    units = _utf16(name)
    return struct.pack(">hhIH", kind, 0, parent, len(units) // 2) + units


def _pack(records: list[bytes]) -> list[list[bytes]]:
    """splits already padded records into nodes in order, filling each node as far as it goes."""
    nodes: list[list[bytes]] = []
    cur: list[bytes] = []
    used = NODE_DESC_BYTES + 2
    for rec in records:
        need = len(rec) + 2
        if cur and used + need > NODE_BYTES:
            nodes.append(cur)
            cur, used = [], NODE_DESC_BYTES + 2
        if used + need > NODE_BYTES:
            raise HfsWriteError("record does not fit in a node")
        cur.append(rec)
        used += need
    if cur:
        nodes.append(cur)
    return nodes


def _node(kind: int, height: int, flink: int, blink: int, records: list[bytes]) -> bytes:
    buf = bytearray(NODE_BYTES)
    struct.pack_into(">IIbBHH", buf, 0, flink, blink, kind, height, len(records), 0)
    off = NODE_DESC_BYTES
    offsets = []
    for rec in records:
        offsets.append(off)
        buf[off:off + len(rec)] = rec
        off += len(rec)
    offsets.append(off)
    for i, value in enumerate(offsets):
        struct.pack_into(">H", buf, NODE_BYTES - 2 * (i + 1), value)
    return bytes(buf)


def _header_node(depth: int, root: int, leaf_records: int, first: int, last: int, total: int,
                 used: int, max_key: int, clump: int, compare: int, attributes: int) -> bytes:
    if total > MAP_BITS_MAX:
        raise HfsWriteError("b-tree needs map nodes, which the writer does not support")
    buf = bytearray(NODE_BYTES)
    struct.pack_into(">IIbBHH", buf, 0, 0, 0, hfsplus.NODE_HEADER, 0, 3, 0)
    struct.pack_into(">HIIIIHHIIHIBBI", buf, NODE_DESC_BYTES, depth, root, leaf_records, first, last,
                     NODE_BYTES, max_key, total, total - used, 0, clump, 0, compare, attributes)
    bitmap = bytearray((total + 7) // 8)
    for i in range(used):
        bitmap[i // 8] |= 0x80 >> (i % 8)
    buf[MAP_OFFSET:MAP_OFFSET + len(bitmap)] = bitmap
    for i, value in enumerate((NODE_DESC_BYTES, NODE_DESC_BYTES + HEADER_REC_BYTES, MAP_OFFSET, NODE_BYTES - 8)):
        struct.pack_into(">H", buf, NODE_BYTES - 2 * (i + 1), value)
    return bytes(buf)


@dataclass
class _Tree:
    """a bulk loaded b-tree: node 0 is the header, leaves follow, then each index level."""

    nodes: list[bytes]
    depth: int
    root: int
    first_leaf: int
    last_leaf: int
    leaf_records: int


def _pad(key: bytes) -> bytes:
    """keys are followed by a pad byte when their length is odd, so record bodies start even."""
    return key + (b"\0" if len(key) & 1 else b"")


def _first_key(rec: bytes) -> bytes:
    return rec[:2 + struct.unpack_from(">H", rec, 0)[0]]


def _build_tree(entries: list[tuple[bytes, bytes]], total_nodes: int, clump: int) -> _Tree:
    """entries are (key with length prefix, record body) in key order."""
    leaves = _pack([_pad(key) + body for key, body in entries])
    body_nodes: list[bytes] = []
    for i, recs in enumerate(leaves):
        number = 1 + i
        body_nodes.append(_node(-1, 1, number + 1 if i + 1 < len(leaves) else 0, number - 1 if i else 0, recs))
    level = [(_first_key(recs[0]), 1 + i) for i, recs in enumerate(leaves)]
    depth = 1
    while len(level) > 1:
        depth += 1
        packed = _pack([_pad(key) + struct.pack(">I", child) for key, child in level])
        base = 1 + len(body_nodes)
        next_level = []
        for i, recs in enumerate(packed):
            body_nodes.append(_node(0, depth, base + i + 1 if i + 1 < len(packed) else 0,
                                    base + i - 1 if i else 0, recs))
            next_level.append((_first_key(recs[0]), base + i))
        level = next_level
    used = 1 + len(body_nodes)
    if used > total_nodes:
        raise HfsWriteError("catalog tree outgrew its allocation")
    root = level[0][1]
    header = _header_node(depth, root, len(entries), 1, len(leaves), total_nodes, used,
                          MAX_KEY_BYTES_CATALOG, clump, KEY_COMPARE_BINARY,
                          ATTR_BIG_KEYS | ATTR_VARIABLE_INDEX_KEYS)
    return _Tree([header] + body_nodes, depth, root, 1, len(leaves), len(entries))


class VolumeBuilder:
    """collects folders, files and symlinks, then lays the whole volume out."""

    def __init__(self, size_bytes: int, name: str = "Data", timestamp: int = FIXED_TIMESTAMP) -> None:
        if size_bytes % BLOCK_BYTES or size_bytes < 256 * BLOCK_BYTES:
            raise HfsWriteError("volume size must be a multiple of 4096 bytes and at least 1 MiB")
        _check_name(name)
        self.size = size_bytes
        self.name = name
        self.timestamp = timestamp
        self._items: dict[str, _Item] = {}
        self._root = _Item(ROOT_CNID, ROOT_PARENT_CNID, name, S_IFDIR | 0o755, 0, 0, True)
        self._next_cnid = FIRST_USER_CNID

    def set_root_attrs(self, mode: int, uid: int, gid: int) -> None:
        self._root.mode = S_IFDIR | (mode & PERM_MASK)
        self._root.uid, self._root.gid = uid, gid

    def _add(self, path: str, mode: int, uid: int, gid: int, *,
             is_dir: bool, is_symlink: bool = False, data: bytes = b"") -> _Item:
        parts = [p for p in path.split("/") if p]
        if not parts:
            raise HfsWriteError("cannot add the root folder")
        for part in parts:
            _check_name(part)
        key = "/" + "/".join(parts)
        if key in self._items:
            raise HfsWriteError(f"duplicate path {key}")
        parent_key = "/" + "/".join(parts[:-1])
        parent = self._root if len(parts) == 1 else self._items.get(parent_key)
        if parent is None or not parent.is_dir:
            raise HfsWriteError(f"parent folder of {key} does not exist")
        kind = S_IFDIR if is_dir else S_IFLNK if is_symlink else S_IFREG
        item = _Item(self._next_cnid, parent.cnid, parts[-1], kind | (mode & PERM_MASK), uid, gid,
                            is_dir, is_symlink, data)
        self._next_cnid += 1
        parent.valence += 1
        if is_dir:
            parent.subdirs += 1
        self._items[key] = item
        return item

    def add_dir(self, path: str, mode: int = 0o755, uid: int = 0, gid: int = 0) -> None:
        self._add(path, mode, uid, gid, is_dir=True)

    def add_file(self, path: str, data: bytes = b"", mode: int = 0o644, uid: int = 0, gid: int = 0) -> None:
        self._add(path, mode, uid, gid, is_dir=False, data=data)

    def add_symlink(self, path: str, target: str, uid: int = 0, gid: int = 0) -> None:
        if not target:
            raise HfsWriteError("empty symlink target")
        self._add(path, 0o755, uid, gid, is_dir=False, is_symlink=True, data=target.encode("utf-8"))

    def _catalog_entries(self) -> list[tuple[bytes, bytes]]:
        entries: list[tuple[bytes, bytes]] = []
        for item in [self._root, *self._items.values()]:
            body = _folder_record(item, self.timestamp) if item.is_dir else _file_record(item, self.timestamp)
            entries.append((_catalog_key(item.parent, item.name), body))
            # every item has a thread record keyed by its own id that names its parent and its own name
            kind = REC_FOLDER_THREAD if item.is_dir else REC_FILE_THREAD
            entries.append((_catalog_key(item.cnid, ""), _thread_record(kind, item.parent, item.name)))
        # keys sort by parent id, then by the utf-16 code units of the name, which is hfsx's binary order
        entries.sort(key=lambda e: (struct.unpack_from(">I", e[0], 2)[0], e[0][8:]))
        return entries

    def build(self) -> HfsxImage:
        total_blocks = self.size // BLOCK_BYTES
        bitmap_bytes = (total_blocks + 7) // 8
        alloc_blocks = -(-bitmap_bytes // BLOCK_BYTES)
        alloc_start = 1
        extents_start = alloc_start + alloc_blocks
        catalog_start = extents_start + EXTENTS_NODES
        entries = self._catalog_entries()
        needed = len(_build_tree(entries, MAP_BITS_MAX, 0).nodes)
        catalog_nodes = max(CATALOG_MIN_NODES, needed * 2)
        data_start = catalog_start + catalog_nodes

        cursor = data_start
        for item in self._items.values():
            if item.is_dir or not item.data:
                continue
            item.start_block = cursor
            item.blocks = -(-len(item.data) // BLOCK_BYTES)
            cursor += item.blocks
        if cursor >= total_blocks - 1:
            raise HfsWriteError("contents do not fit in the volume")
        # file records now carry their extents, so the entries are rebuilt before packing
        tree = _build_tree(self._catalog_entries(), catalog_nodes, catalog_nodes * NODE_BYTES)

        regions: list[tuple[int, bytes]] = []
        regions.append((catalog_start * BLOCK_BYTES, b"".join(tree.nodes)))
        extents_header = _header_node(0, 0, 0, 0, 0, EXTENTS_NODES, 1, MAX_KEY_BYTES_EXTENTS,
                                      EXTENTS_NODES * NODE_BYTES, 0, ATTR_BIG_KEYS)
        regions.append((extents_start * BLOCK_BYTES, extents_header))
        for item in self._items.values():
            if item.blocks:
                regions.append((item.start_block * BLOCK_BYTES, item.data))

        bitmap = bytearray(alloc_blocks * BLOCK_BYTES)
        used_blocks = cursor + 1
        for block in range(cursor):
            bitmap[block // 8] |= 0x80 >> (block % 8)
        last = total_blocks - 1
        bitmap[last // 8] |= 0x80 >> (last % 8)
        regions.append((alloc_start * BLOCK_BYTES, bytes(bitmap)))

        files = sum(1 for i in self._items.values() if not i.is_dir)
        folders = sum(1 for i in self._items.values() if i.is_dir)
        header = bytearray(VOLUME_HEADER_BYTES)
        struct.pack_into(">2sHII", header, 0, b"HX", 5, VOL_ATTR_UNMOUNTED, struct.unpack(">I", MOUNT_VERSION)[0])
        struct.pack_into(">IIII", header, 12, 0, self.timestamp, self.timestamp, 0)
        struct.pack_into(">II", header, 28, self.timestamp, files)
        struct.pack_into(">IIIIIIII", header, 36, folders, BLOCK_BYTES, total_blocks,
                         total_blocks - used_blocks, cursor, DATA_CLUMP_BYTES, DATA_CLUMP_BYTES,
                         self._next_cnid)
        struct.pack_into(">IQ", header, 68, 1, 1)
        # the last two finder info words carry a stable volume id
        header[104:112] = uuid.uuid5(uuid.NAMESPACE_OID, f"fourscore-volume-{self.name}").bytes[:8]
        header[112:192] = _fork(alloc_blocks * BLOCK_BYTES, BLOCK_BYTES, alloc_start, alloc_blocks)
        header[192:272] = _fork(EXTENTS_NODES * NODE_BYTES, EXTENTS_NODES * NODE_BYTES, extents_start,
                                EXTENTS_NODES)
        header[272:352] = _fork(catalog_nodes * NODE_BYTES, catalog_nodes * NODE_BYTES, catalog_start,
                                catalog_nodes)
        regions.append((HEADER_OFFSET, bytes(header)))
        regions.append((self.size - HEADER_OFFSET, bytes(header)))
        return HfsxImage(self.size, tuple(sorted(regions)))


def populate_from_template(builder: VolumeBuilder, src: hfsplus.Volume, template_path: str) -> None:
    """replays a folder tree of src (modes and owners included) at the root of the new volume."""
    root = src.resolve(template_path, follow_final_symlink=True)
    builder.set_root_attrs(root.mode, root.uid, root.gid)
    for path, entry in src.walk(root):
        perm = entry.mode & PERM_MASK
        if entry.is_dir:
            builder.add_dir(path, perm, entry.uid, entry.gid)
        elif entry.is_symlink:
            builder.add_symlink(path, src.read_file(entry).decode("utf-8"), entry.uid, entry.gid)
        else:
            builder.add_file(path, src.read_file(entry), perm, entry.uid, entry.gid)


def format_empty(size_bytes: int, name: str = "Data") -> HfsxImage:
    return VolumeBuilder(size_bytes, name).build()

