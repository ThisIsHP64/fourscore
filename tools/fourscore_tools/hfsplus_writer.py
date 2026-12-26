"""hfsx volume writer: formats a fresh case sensitive volume and fills it from a template.

this is the offline stand-in for what a real restore does on the device (newfs_hfs, then a
copy of the rootfs var template). the result is an hfsx volume, optionally journaled like the
device's own data volume, with one contiguous extent per file, so every structure can be laid
out in a single pass.
output is a list of regions that are written into a sparse file, since a data volume is
mostly free space.
"""

from __future__ import annotations

import os
import struct
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from . import hfsplus

# default allocation block and b-tree node size; the builder can use larger ones (the
# device's data volume matches the 8 KiB flash sector, see DEVICE_BLOCK_BYTES)
BLOCK_BYTES = 4096
NODE_BYTES = 4096
# apple's 5.1.1 volumes use 8 KiB blocks and 8 KiB nodes in every b-tree, the size of one ftl
# sector. with 4 KiB blocks the guest kernel set jhdr_size to 4 KiB and, after an unclean stop,
# failed the journal replay with a silent EINVAL so /var never mounted; 8 KiB blocks replay
DEVICE_BLOCK_BYTES = 8192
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


def map_bits_max(node: int = NODE_BYTES) -> int:
    """nodes a header node's map record can describe, more would need map nodes."""
    return (node - MAP_OFFSET - 8) * 8


MAP_BITS_MAX = map_bits_max()

FLAG_FILE_THREAD = 0x0002
FLAG_FOLDER_COUNT = 0x0010
VOL_ATTR_UNMOUNTED = 0x0100
VOL_ATTR_JOURNALED = 0x2000
MOUNT_VERSION = b"10.0"
JOURNALED_MOUNT_VERSION = b"HFSJ"

# journal layout copied from the 5.1.1 root filesystem: an info block naming an in volume
# journal whose header is little endian (the device's native order), 512 byte header and
# 32 KiB block lists, and an 8 MiB journal (newfs_hfs's size for small volumes)
DEFAULT_JOURNAL_BYTES = 8 << 20
JOURNAL_INFO_IN_FS = 0x1
JOURNAL_MAGIC = 0x4A4E4C78
JOURNAL_ENDIAN = 0x12345678
JOURNAL_HEADER_BYTES = 512
JOURNAL_BLHDR_BYTES = 0x8000
# the checksum covers the header up to, not including, the sequence number
JOURNAL_CKSUM_BYTES = 44
JOURNAL_FINDER_INFO = b"jrnlhfs+" + struct.pack(">H", 0x5000)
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
    # set for files whose extent is laid out by the builder instead of holding data
    reserved_bytes: int = 0
    finder_info: bytes = b""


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
    user_info[:len(item.finder_info)] = item.finder_info
    size = item.reserved_bytes or len(item.data)
    return (head + _bsd(item.uid, item.gid, item.mode) + bytes(user_info) + bytes(16) + bytes(8)
            + _fork(size, 0, item.start_block, item.blocks) + _fork(0, 0, 0, 0))


def journal_checksum(header: bytes) -> int:
    """xnu's calc_checksum over the journal header with its checksum field zeroed."""
    cksum = 0
    for byte in header[:JOURNAL_CKSUM_BYTES]:
        cksum = ((cksum << 8) ^ (cksum + byte)) & 0xFFFFFFFF
    return ~cksum & 0xFFFFFFFF


def journal_header(size: int) -> bytes:
    """an empty journal: start equals end, both just past the header."""
    buf = bytearray(JOURNAL_HEADER_BYTES)
    struct.pack_into("<IIQQQIII", buf, 0, JOURNAL_MAGIC, JOURNAL_ENDIAN, JOURNAL_HEADER_BYTES,
                     JOURNAL_HEADER_BYTES, size, JOURNAL_BLHDR_BYTES, 0, JOURNAL_HEADER_BYTES)
    struct.pack_into("<I", buf, 36, journal_checksum(bytes(buf)))
    return bytes(buf)


def _thread_record(kind: int, parent: int, name: str) -> bytes:
    units = _utf16(name)
    return struct.pack(">hhIH", kind, 0, parent, len(units) // 2) + units


def _pack(records: list[bytes], node: int) -> list[list[bytes]]:
    """splits already padded records into nodes in order, filling each node as far as it goes."""
    nodes: list[list[bytes]] = []
    cur: list[bytes] = []
    used = NODE_DESC_BYTES + 2
    for rec in records:
        need = len(rec) + 2
        if cur and used + need > node:
            nodes.append(cur)
            cur, used = [], NODE_DESC_BYTES + 2
        if used + need > node:
            raise HfsWriteError("record does not fit in a node")
        cur.append(rec)
        used += need
    if cur:
        nodes.append(cur)
    return nodes


def _node(kind: int, height: int, flink: int, blink: int, records: list[bytes], node: int) -> bytes:
    buf = bytearray(node)
    struct.pack_into(">IIbBHH", buf, 0, flink, blink, kind, height, len(records), 0)
    off = NODE_DESC_BYTES
    offsets = []
    for rec in records:
        offsets.append(off)
        buf[off:off + len(rec)] = rec
        off += len(rec)
    offsets.append(off)
    for i, value in enumerate(offsets):
        struct.pack_into(">H", buf, node - 2 * (i + 1), value)
    return bytes(buf)


def _header_node(depth: int, root: int, leaf_records: int, first: int, last: int, total: int,
                 used: int, max_key: int, clump: int, compare: int, attributes: int,
                 node: int = NODE_BYTES) -> bytes:
    if total > map_bits_max(node):
        raise HfsWriteError("b-tree needs map nodes, which the writer does not support")
    buf = bytearray(node)
    struct.pack_into(">IIbBHH", buf, 0, 0, 0, hfsplus.NODE_HEADER, 0, 3, 0)
    struct.pack_into(">HIIIIHHIIHIBBI", buf, NODE_DESC_BYTES, depth, root, leaf_records, first, last,
                     node, max_key, total, total - used, 0, clump, 0, compare, attributes)
    bitmap = bytearray((total + 7) // 8)
    for i in range(used):
        bitmap[i // 8] |= 0x80 >> (i % 8)
    buf[MAP_OFFSET:MAP_OFFSET + len(bitmap)] = bitmap
    for i, value in enumerate((NODE_DESC_BYTES, NODE_DESC_BYTES + HEADER_REC_BYTES, MAP_OFFSET, node - 8)):
        struct.pack_into(">H", buf, node - 2 * (i + 1), value)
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


def _build_tree(entries: list[tuple[bytes, bytes]], total_nodes: int, clump: int,
                node: int = NODE_BYTES) -> _Tree:
    """entries are (key with length prefix, record body) in key order."""
    leaves = _pack([_pad(key) + body for key, body in entries], node)
    body_nodes: list[bytes] = []
    for i, recs in enumerate(leaves):
        number = 1 + i
        body_nodes.append(_node(-1, 1, number + 1 if i + 1 < len(leaves) else 0, number - 1 if i else 0, recs,
                                node))
    level = [(_first_key(recs[0]), 1 + i) for i, recs in enumerate(leaves)]
    depth = 1
    while len(level) > 1:
        depth += 1
        packed = _pack([_pad(key) + struct.pack(">I", child) for key, child in level], node)
        base = 1 + len(body_nodes)
        next_level = []
        for i, recs in enumerate(packed):
            body_nodes.append(_node(0, depth, base + i + 1 if i + 1 < len(packed) else 0,
                                    base + i - 1 if i else 0, recs, node))
            next_level.append((_first_key(recs[0]), base + i))
        level = next_level
    used = 1 + len(body_nodes)
    if used > total_nodes:
        raise HfsWriteError("catalog tree outgrew its allocation")
    root = level[0][1]
    header = _header_node(depth, root, len(entries), 1, len(leaves), total_nodes, used,
                          MAX_KEY_BYTES_CATALOG, clump, KEY_COMPARE_BINARY,
                          ATTR_BIG_KEYS | ATTR_VARIABLE_INDEX_KEYS, node)
    return _Tree([header] + body_nodes, depth, root, 1, len(leaves), len(entries))


class VolumeBuilder:
    """collects folders, files and symlinks, then lays the whole volume out.

    block_bytes sets both the allocation block and the b-tree node size, as apple's volumes do."""

    def __init__(self, size_bytes: int, name: str = "Data", timestamp: int = FIXED_TIMESTAMP,
                 journal_bytes: int = 0, block_bytes: int = BLOCK_BYTES) -> None:
        if block_bytes < 4096 or block_bytes & (block_bytes - 1) or block_bytes > 65536:
            raise HfsWriteError("block size must be a power of two from 4096 to 65536 bytes")
        if size_bytes % block_bytes or size_bytes < max(256 * block_bytes, 1 << 20):
            raise HfsWriteError("volume size must be a multiple of the block size and at least 1 MiB")
        if journal_bytes < 0 or journal_bytes % block_bytes or (journal_bytes and journal_bytes < (1 << 20)):
            raise HfsWriteError("journal size must be 0 or a multiple of the block size of at least 1 MiB")
        _check_name(name)
        self.block = block_bytes
        self.size = size_bytes
        self._journal_bytes = journal_bytes
        self.name = name
        self.timestamp = timestamp
        self._items: dict[str, _Item] = {}
        self._root = _Item(ROOT_CNID, ROOT_PARENT_CNID, name, S_IFDIR | 0o755, 0, 0, True)
        self._next_cnid = FIRST_USER_CNID
        self._journal: tuple[_Item, _Item] | None = None
        if journal_bytes:
            # added first so they take ids 16 and 17, as newfs_hfs leaves them
            journal = self._add(".journal", 0, 0, 0, is_dir=False)
            info = self._add(".journal_info_block", 0, 0, 0, is_dir=False)
            journal.reserved_bytes, info.reserved_bytes = journal_bytes, block_bytes
            journal.finder_info = info.finder_info = JOURNAL_FINDER_INFO
            self._journal = (journal, info)

    def set_size(self, size_bytes: int) -> None:
        """changes the volume size before build, for callers that size the volume from its contents."""
        if size_bytes % self.block or size_bytes < max(256 * self.block, 1 << 20):
            raise HfsWriteError("volume size must be a multiple of the block size and at least 1 MiB")
        self.size = size_bytes

    def _catalog_nodes(self) -> int:
        needed = len(_build_tree(self._catalog_entries(), map_bits_max(self.block), 0, self.block).nodes)
        return max(CATALOG_MIN_NODES, needed * 2)

    def required_bytes(self) -> int:
        """the smallest volume size that holds the current contents, mirroring build's layout."""
        bb = self.block
        data_blocks = sum(-(-len(i.data) // bb) for i in self._items.values() if not i.is_dir and i.data)
        journal_blocks = (self._journal_bytes // bb + 1) if self._journal is not None else 0
        # header block, extents and catalog trees, contents, and build's rule that the last used
        # block sits below the alternate header block
        fixed = 1 + EXTENTS_NODES + self._catalog_nodes() + journal_blocks + data_blocks + 2
        # the allocation bitmap grows with the volume (one bitmap block maps 8 * bb blocks), so
        # iterate to the fixed point
        total = fixed
        while True:
            grown = fixed + -(-total // (8 * bb))
            if grown == total:
                break
            total = grown
        return max(total, 256) * bb

    def exists(self, path: str) -> bool:
        return path == "/" or self._key(path) in self._items

    def is_dir(self, path: str) -> bool:
        if path == "/":
            return True
        item = self._items.get(self._key(path))
        return item is not None and item.is_dir

    def replace_file(self, path: str, data: bytes, mode: int | None = None, uid: int | None = None,
                     gid: int | None = None) -> None:
        """swaps the content (and optionally the owner and mode) of a file added earlier."""
        item = self._items.get(self._key(path))
        if item is None or item.is_dir or item.is_symlink:
            raise HfsWriteError(f"{path} is not a regular file of this volume")
        item.data = data
        if mode is not None:
            item.mode = S_IFREG | (mode & PERM_MASK)
        if uid is not None:
            item.uid = uid
        if gid is not None:
            item.gid = gid

    def read(self, path: str) -> bytes:
        item = self._items.get(self._key(path))
        if item is None or item.is_dir:
            raise HfsWriteError(f"{path} is not a file of this volume")
        return item.data

    @staticmethod
    def _key(path: str) -> str:
        return "/" + "/".join(p for p in path.split("/") if p)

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
        bb = self.block
        total_blocks = self.size // bb
        bitmap_bytes = (total_blocks + 7) // 8
        alloc_blocks = -(-bitmap_bytes // bb)
        alloc_start = 1
        extents_start = alloc_start + alloc_blocks
        catalog_start = extents_start + EXTENTS_NODES
        catalog_nodes = self._catalog_nodes()
        data_start = catalog_start + catalog_nodes

        cursor = data_start
        if self._journal is not None:
            for item in (self._journal[1], self._journal[0]):
                item.start_block = cursor
                item.blocks = item.reserved_bytes // bb
                cursor += item.blocks
        for item in self._items.values():
            if item.is_dir or not item.data:
                continue
            item.start_block = cursor
            item.blocks = -(-len(item.data) // bb)
            cursor += item.blocks
        if cursor >= total_blocks - 1:
            raise HfsWriteError("contents do not fit in the volume")
        # file records now carry their extents, so the entries are rebuilt before packing
        tree = _build_tree(self._catalog_entries(), catalog_nodes, catalog_nodes * bb, bb)

        regions: list[tuple[int, bytes]] = []
        regions.append((catalog_start * bb, b"".join(tree.nodes)))
        extents_header = _header_node(0, 0, 0, 0, 0, EXTENTS_NODES, 1, MAX_KEY_BYTES_EXTENTS,
                                      EXTENTS_NODES * bb, 0, ATTR_BIG_KEYS, bb)
        regions.append((extents_start * bb, extents_header))
        for item in self._items.values():
            if item.blocks and item.data:
                regions.append((item.start_block * bb, item.data))
        attributes, mount_version, info_block = VOL_ATTR_UNMOUNTED, MOUNT_VERSION, 0
        if self._journal is not None:
            journal, info = self._journal
            jib = bytearray(bb)
            struct.pack_into(">I", jib, 0, JOURNAL_INFO_IN_FS)
            struct.pack_into(">QQ", jib, 36, journal.start_block * bb, journal.reserved_bytes)
            regions.append((info.start_block * bb, bytes(jib)))
            regions.append((journal.start_block * bb, journal_header(journal.reserved_bytes)))
            attributes |= VOL_ATTR_JOURNALED
            mount_version, info_block = JOURNALED_MOUNT_VERSION, info.start_block

        bitmap = bytearray(alloc_blocks * bb)
        used_blocks = cursor + 1
        for block in range(cursor):
            bitmap[block // 8] |= 0x80 >> (block % 8)
        last = total_blocks - 1
        bitmap[last // 8] |= 0x80 >> (last % 8)
        regions.append((alloc_start * bb, bytes(bitmap)))

        files = sum(1 for i in self._items.values() if not i.is_dir)
        folders = sum(1 for i in self._items.values() if i.is_dir)
        header = bytearray(VOLUME_HEADER_BYTES)
        struct.pack_into(">2sHI4s", header, 0, b"HX", 5, attributes, mount_version)
        struct.pack_into(">IIII", header, 12, info_block, self.timestamp, self.timestamp, 0)
        struct.pack_into(">II", header, 28, self.timestamp, files)
        struct.pack_into(">IIIIIIII", header, 36, folders, bb, total_blocks,
                         total_blocks - used_blocks, cursor, DATA_CLUMP_BYTES, DATA_CLUMP_BYTES,
                         self._next_cnid)
        struct.pack_into(">IQ", header, 68, 1, 1)
        # the last two finder info words carry a stable volume id
        header[104:112] = uuid.uuid5(uuid.NAMESPACE_OID, f"fourscore-volume-{self.name}").bytes[:8]
        header[112:192] = _fork(alloc_blocks * bb, bb, alloc_start, alloc_blocks)
        header[192:272] = _fork(EXTENTS_NODES * bb, EXTENTS_NODES * bb, extents_start,
                                EXTENTS_NODES)
        header[272:352] = _fork(catalog_nodes * bb, catalog_nodes * bb, catalog_start,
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


# hfs+ bookkeeping a copy must not replay: the private folders that hold hard link targets
# (links are materialized as plain copies) and the journal, which the builder recreates
COPY_SKIP_ROOT_NAMES = frozenset({hfsplus.PRIVATE_DATA_DIR, hfsplus.PRIVATE_DIR_DATA_DIR,
                                  ".journal", ".journal_info_block"})


def copy_volume(builder: VolumeBuilder, src: hfsplus.Volume, leave_out: Callable[[str], bool] = lambda _path: False) -> int:
    """replays a whole volume, decompressing files and turning hard links into copies.

    paths leave_out accepts are not copied; it has to accept everything below a folder it accepts.

    extended attributes are not carried over (the builder has no attributes tree); on the
    5.1.1 root filesystem that drops decmpfs, which is undone here, and two security acls.
    returns the number of entries copied.
    """
    root = src.resolve("/")
    builder.set_root_attrs(root.mode, root.uid, root.gid)
    count = 0
    for child in src.listdir(root):
        if child.name in COPY_SKIP_ROOT_NAMES:
            continue
        path = f"/{child.name}"
        if leave_out(path):
            continue
        _copy_entry(builder, src, path, child)
        count += 1
        if child.is_dir:
            for sub_path, entry in src.walk(child, path):
                if leave_out(sub_path):
                    continue
                _copy_entry(builder, src, sub_path, entry)
                count += 1
    return count


def _copy_entry(builder: VolumeBuilder, src: hfsplus.Volume, path: str, entry: hfsplus.Entry) -> None:
    if entry.is_dir:
        builder.add_dir(path, entry.mode & PERM_MASK, entry.uid, entry.gid)
    elif entry.is_symlink:
        builder.add_symlink(path, src.read_file(entry).decode("utf-8"), entry.uid, entry.gid)
    else:
        # a hard link record carries placeholder permissions, the iNode file holds the real ones
        meta = src.link_target(entry)
        builder.add_file(path, src.read_file(entry), meta.mode & PERM_MASK, meta.uid, meta.gid)


def format_empty(size_bytes: int, name: str = "Data", journal_bytes: int = 0,
                 block_bytes: int = BLOCK_BYTES) -> HfsxImage:
    return VolumeBuilder(size_bytes, name, journal_bytes=journal_bytes, block_bytes=block_bytes).build()

