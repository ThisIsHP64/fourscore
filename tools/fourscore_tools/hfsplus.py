"""read-only hfs+ and hfsx volume reader with decmpfs (zlib) support.

the ios 5 root filesystem keeps most system binaries in apple's transparent
compression (decmpfs), so a plain byte search of the image never sees their
strings. this reader walks the catalog and attributes b-trees, joins extent
overflow records and inflates both inline and resource fork compressed files.
the journal is ignored: images taken from an ipsw are always cleanly unmounted.
"""

from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass
from typing import Callable, Iterator

HEADER_OFFSET = 1024
SIGNATURE_HFSPLUS = b"H+"
SIGNATURE_HFSX = b"HX"
FORK_BYTES = 80
INLINE_EXTENTS = 8
ROOT_PARENT_ID = 1
ROOT_FOLDER_ID = 2
EXTENTS_FILE_ID = 3
CATALOG_FILE_ID = 4
ATTRIBUTES_FILE_ID = 8
FORK_DATA = 0x00
FORK_RESOURCE = 0xFF

REC_FOLDER = 1
REC_FILE = 2

NODE_LEAF = -1
NODE_INDEX = 0
NODE_HEADER = 1

ATTR_INLINE = 0x10
DECMPFS_ATTR = "com.apple.decmpfs"
DECMPFS_MAGIC = 0x636D7066
DECMPFS_ZLIB_INLINE = 3
DECMPFS_ZLIB_RSRC = 4
DECMPFS_BLOCK_BYTES = 0x10000
RSRC_TABLE_OFFSET = 0x104

S_IFMT = 0xF000
S_IFLNK = 0xA000
S_IFDIR = 0x4000

# a file hard link is a catalog file record with this finder type and creator whose bsd
# special field names the iNode<n> file that holds the content inside the private folder
HARDLINK_FINDER = b"hlnkhfs+"
# folder hard links (time machine only) use this pair; nothing on the device should carry one
DIR_HARDLINK_FINDER = b"fdrpMACS"
PRIVATE_DATA_DIR = "\0\0\0\0HFS+ Private Data"
PRIVATE_DIR_DATA_DIR = ".HFS+ Private Directory Data\r"


Compare = Callable[[bytes, bytes], int]


class HfsError(ValueError):
    """raised when the volume is malformed or a path does not resolve."""


@dataclass(frozen=True)
class Extent:
    start: int
    count: int


@dataclass(frozen=True)
class Fork:
    size: int
    total_blocks: int
    extents: tuple[Extent, ...]


@dataclass(frozen=True)
class Entry:
    """one catalog entry: a file or a folder."""

    parent_id: int
    name: str
    is_dir: bool
    cnid: int
    mode: int
    data: Fork | None
    rsrc: Fork | None
    uid: int = 0
    gid: int = 0
    # iNode number of a file hard link, 0 for every other entry
    link_inode: int = 0
    # set for a folder hard link record, which the reader cannot follow
    dir_link: bool = False

    @property
    def is_symlink(self) -> bool:
        return (self.mode & S_IFMT) == S_IFLNK


def _parse_fork(buf: bytes, off: int) -> Fork:
    size, _clump, blocks = struct.unpack_from(">QII", buf, off)
    extents = []
    for i in range(INLINE_EXTENTS):
        start, count = struct.unpack_from(">II", buf, off + 16 + i * 8)
        if count:
            extents.append(Extent(start, count))
    return Fork(size, blocks, tuple(extents))


class Volume:
    """an hfs+ or hfsx volume inside a raw image file."""

    def __init__(self, path: str) -> None:
        self._f = open(path, "rb")
        self._f.seek(HEADER_OFFSET)
        hdr = self._f.read(512)
        sig = hdr[0:2]
        if sig not in (SIGNATURE_HFSPLUS, SIGNATURE_HFSX):
            raise HfsError(f"not an hfs+ volume, signature {sig!r}")
        self.case_sensitive = sig == SIGNATURE_HFSX
        self.block_size: int = struct.unpack_from(">I", hdr, 40)[0]
        self.total_blocks = struct.unpack_from(">I", hdr, 44)[0]
        self._extents_fork = _parse_fork(hdr, 192)
        self._catalog_fork = _parse_fork(hdr, 272)
        self._attrs_fork = _parse_fork(hdr, 352)
        self._overflow: dict[tuple[int, int], list[tuple[int, Extent]]] | None = None
        self._catalog = _BTree(self, self._catalog_fork, CATALOG_FILE_ID, FORK_DATA)
        self._attrs = _BTree(self, self._attrs_fork, ATTRIBUTES_FILE_ID, FORK_DATA) if self._attrs_fork.size else None

    def close(self) -> None:
        self._f.close()

    def __enter__(self) -> "Volume":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    # extent overflow records are keyed by (fork type, file id) and hold the start block of
    # the first extent they describe, so a fork with more than 8 extents is stitched together
    def _load_overflow(self) -> dict[tuple[int, int], list[tuple[int, Extent]]]:
        if self._overflow is None:
            table: dict[tuple[int, int], list[tuple[int, Extent]]] = {}
            tree = _BTree(self, self._extents_fork, EXTENTS_FILE_ID, FORK_DATA)
            for key, rec in tree.leaves():
                fork_type, file_id, start = struct.unpack_from(">BxII", key, 0)
                lst = table.setdefault((fork_type, file_id), [])
                for i in range(INLINE_EXTENTS):
                    s, c = struct.unpack_from(">II", rec, i * 8)
                    if c:
                        lst.append((start, Extent(s, c)))
                        start += c
            self._overflow = table
        return self._overflow

    def _all_extents(self, fork: Fork, file_id: int, fork_type: int) -> list[Extent]:
        extents = list(fork.extents)
        if sum(e.count for e in extents) < fork.total_blocks:
            if file_id == EXTENTS_FILE_ID:
                raise HfsError("extents file with overflow extents is not supported")
            extents += [e for _, e in self._load_overflow().get((fork_type, file_id), [])]
        return extents

    def read_fork(self, fork: Fork, file_id: int, fork_type: int) -> bytes:
        out = bytearray()
        remaining = fork.size
        for ext in self._all_extents(fork, file_id, fork_type):
            if remaining <= 0:
                break
            self._f.seek(ext.start * self.block_size)
            take = min(remaining, ext.count * self.block_size)
            out += self._f.read(take)
            remaining -= take
        if remaining > 0:
            raise HfsError(f"fork of file {file_id} is shorter than its logical size")
        return bytes(out)

    def fork_image_offset(self, fork: Fork, file_id: int, fork_type: int, offset: int) -> int:
        """maps a byte offset inside a fork to its absolute offset in the image file."""
        skip = offset
        for ext in self._all_extents(fork, file_id, fork_type):
            span = ext.count * self.block_size
            if skip < span:
                return ext.start * self.block_size + skip
            skip -= span
        raise HfsError(f"offset {offset} lies beyond the extents of file {file_id}")

    # catalog access

    def _catalog_key(self, parent: int, name: str) -> bytes:
        units = name.encode("utf-16-be")
        return struct.pack(">IH", parent, len(units) // 2) + units

    def lookup(self, parent: int, name: str) -> Entry | None:
        key = self._catalog_key(parent, name)
        found = self._catalog.find(key, self._compare_catalog)
        return None if found is None else self._entry(*found)

    def _compare_catalog(self, a: bytes, b: bytes) -> int:
        pa, pb = struct.unpack_from(">I", a, 0)[0], struct.unpack_from(">I", b, 0)[0]
        if pa != pb:
            return -1 if pa < pb else 1
        na, nb = a[6:], b[6:]
        if not self.case_sensitive:
            na, nb = _fold(na), _fold(nb)
        return (na > nb) - (na < nb)

    def _entry(self, key: bytes, rec: bytes) -> Entry:
        parent = struct.unpack_from(">I", key, 0)[0]
        nlen = struct.unpack_from(">H", key, 4)[0]
        name = key[6:6 + nlen * 2].decode("utf-16-be")
        kind = struct.unpack_from(">h", rec, 0)[0]
        if kind == REC_FOLDER:
            cnid = struct.unpack_from(">I", rec, 8)[0]
            mode = struct.unpack_from(">H", rec, 42)[0]
            uid, gid = struct.unpack_from(">II", rec, 32)
            return Entry(parent, name, True, cnid, mode, None, None, uid, gid)
        if kind == REC_FILE:
            cnid = struct.unpack_from(">I", rec, 8)[0]
            mode = struct.unpack_from(">H", rec, 42)[0]
            uid, gid = struct.unpack_from(">II", rec, 32)
            finder = rec[48:56]
            link_inode = struct.unpack_from(">I", rec, 44)[0] if finder == HARDLINK_FINDER else 0
            return Entry(parent, name, False, cnid, mode, _parse_fork(rec, 88), _parse_fork(rec, 168), uid, gid,
                         link_inode, finder == DIR_HARDLINK_FINDER)
        raise HfsError(f"unexpected catalog record type {kind}")

    def resolve(self, path: str, follow_final_symlink: bool = False, _depth: int = 0) -> Entry:
        """walks an absolute posix path, following symlinks on every component but the last."""
        if _depth > 16:
            raise HfsError("too many symlink levels")
        parts = [p for p in path.split("/") if p]
        if not parts:
            return self.root()
        cur = Entry(ROOT_PARENT_ID, "", True, ROOT_FOLDER_ID, S_IFDIR, None, None)
        done: list[str] = []
        for i, part in enumerate(parts):
            nxt = self.lookup(cur.cnid, part)
            if nxt is None:
                raise HfsError(f"no such path: /{'/'.join(done + [part])}")
            last = i == len(parts) - 1
            if nxt.is_symlink and (not last or follow_final_symlink):
                target = self.read_file(nxt).decode("utf-8")
                base = "/" + "/".join(done)
                full = target if target.startswith("/") else f"{base}/{target}"
                rest = "/".join(parts[i + 1:])
                return self.resolve(f"{full}/{rest}" if rest else full, follow_final_symlink, _depth + 1)
            done.append(part)
            cur = nxt
        return cur

    def listdir(self, entry: Entry) -> list[Entry]:
        if not entry.is_dir:
            raise HfsError(f"{entry.name} is not a directory")
        out = []
        for key, rec in self._catalog.leaves_from(struct.pack(">IH", entry.cnid, 0), self._compare_catalog):
            if struct.unpack_from(">I", key, 0)[0] != entry.cnid:
                break
            kind = struct.unpack_from(">h", rec, 0)[0]
            if kind in (REC_FILE, REC_FOLDER):
                out.append(self._entry(key, rec))
        return out

    def volume_name(self) -> str:
        """the root folder's name, which is the volume label."""
        found = self._catalog.find(self._catalog_key(ROOT_FOLDER_ID, ""), self._compare_catalog)
        if found is None:
            raise HfsError("root folder thread record missing")
        rec = found[1]
        nlen = struct.unpack_from(">H", rec, 8)[0]
        return rec[10:10 + nlen * 2].decode("utf-16-be")

    def root(self) -> Entry:
        """the root folder's own catalog record, which carries the real mode and owner of /."""
        found = self.lookup(ROOT_PARENT_ID, self.volume_name())
        if found is None or not found.is_dir or found.cnid != ROOT_FOLDER_ID:
            raise HfsError("root folder record missing")
        return found

    def link_target(self, entry: Entry) -> Entry:
        """returns the iNode file behind a file hard link, or the entry itself for any other file."""
        if not entry.link_inode:
            return entry
        private = self.lookup(ROOT_FOLDER_ID, PRIVATE_DATA_DIR)
        node = None if private is None else self.lookup(private.cnid, f"iNode{entry.link_inode}")
        if node is None:
            raise HfsError(f"{entry.name}: hard link target iNode{entry.link_inode} missing")
        return node

    # file content

    def _decmpfs_header(self, entry: Entry) -> bytes | None:
        if self._attrs is None:
            return None
        name = DECMPFS_ATTR.encode("utf-16-be")
        key = struct.pack(">HII", 0, entry.cnid, 0) + struct.pack(">H", len(name) // 2) + name
        found = self._attrs.find(key, _compare_attr)
        if found is None:
            return None
        rec = found[1]
        if struct.unpack_from(">I", rec, 0)[0] != ATTR_INLINE:
            return None
        size = struct.unpack_from(">I", rec, 12)[0]
        return rec[16:16 + size]

    def decmpfs_kind(self, entry: Entry) -> int | None:
        """returns the decmpfs compression type of a file, None for a plain file."""
        attr = self._decmpfs_header(entry)
        if attr is None or len(attr) < 16:
            return None
        magic, kind = struct.unpack_from("<II", attr, 0)
        return int(kind) if magic == DECMPFS_MAGIC else None

    def attr_leaf(self, cnid: int, name: str) -> tuple[int, int, int] | None:
        """locates an attribute record: (node index, node size, record index inside the node)."""
        if self._attrs is None:
            return None
        units = name.encode("utf-16-be")
        key = struct.pack(">HII", 0, cnid, 0) + struct.pack(">H", len(units) // 2) + units
        return self._attrs.locate(key, _compare_attr)

    @property
    def attrs_fork(self) -> Fork:
        return self._attrs_fork

    def read_file(self, entry: Entry) -> bytes:
        """returns the data fork, inflating decmpfs files transparently."""
        if entry.is_dir or entry.data is None:
            raise HfsError(f"{entry.name} is a directory")
        if entry.dir_link:
            raise HfsError(f"{entry.name}: folder hard links are not supported")
        entry = self.link_target(entry)
        if entry.data is None:
            # the hard link resolved to a record without a data fork, which only a damaged volume has
            raise HfsError(f"{entry.name}: hard link target has no data fork")
        attr = self._decmpfs_header(entry)
        if attr is not None and len(attr) >= 16:
            magic, kind, size = struct.unpack_from("<IIQ", attr, 0)
            if magic == DECMPFS_MAGIC:
                return self._read_decmpfs(entry, attr, kind, size)
        return self.read_fork(entry.data, entry.cnid, FORK_DATA)

    def _read_decmpfs(self, entry: Entry, attr: bytes, kind: int, size: int) -> bytes:
        if kind == DECMPFS_ZLIB_INLINE:
            body = attr[16:]
            if body and (body[0] & 0x0F) == 0x0F:
                return body[1:1 + size]
            return zlib.decompress(body)
        if kind == DECMPFS_ZLIB_RSRC:
            if entry.rsrc is None or entry.rsrc.size == 0:
                raise HfsError(f"{entry.name}: decmpfs resource fork missing")
            rsrc = self.read_fork(entry.rsrc, entry.cnid, FORK_RESOURCE)
            blocks = struct.unpack_from("<I", rsrc, RSRC_TABLE_OFFSET)[0]
            out = bytearray()
            for i in range(blocks):
                off, length = struct.unpack_from("<II", rsrc, RSRC_TABLE_OFFSET + 4 + i * 8)
                chunk = rsrc[RSRC_TABLE_OFFSET + off:RSRC_TABLE_OFFSET + off + length]
                # a block stored raw starts with 0xff, everything else is a zlib stream
                out += chunk[1:] if chunk[:1] == b"\xff" else zlib.decompress(chunk)
            return bytes(out[:size])
        raise HfsError(f"{entry.name}: unsupported decmpfs type {kind}")

    def walk(self, entry: Entry, prefix: str = "") -> Iterator[tuple[str, Entry]]:
        """yields every descendant path of a folder, depth first."""
        for child in self.listdir(entry):
            path = f"{prefix}/{child.name}"
            yield path, child
            if child.is_dir:
                yield from self.walk(child, path)


def _fold(units: bytes) -> bytes:
    # hfs+ compares names case insensitively, ascii folding covers every system path here
    text = units.decode("utf-16-be", errors="replace").lower()
    return text.encode("utf-16-be", errors="replace")


def _compare_attr(a: bytes, b: bytes) -> int:
    fa, fb = struct.unpack_from(">I", a, 2)[0], struct.unpack_from(">I", b, 2)[0]
    if fa != fb:
        return -1 if fa < fb else 1
    na, nb = _fold(a[12:12 + struct.unpack_from(">H", a, 10)[0] * 2]), _fold(b[12:12 + struct.unpack_from(">H", b, 10)[0] * 2])
    if na != nb:
        return -1 if na < nb else 1
    sa, sb = struct.unpack_from(">I", a, 6)[0], struct.unpack_from(">I", b, 6)[0]
    return int(sa > sb) - int(sa < sb)


class _BTree:
    """minimal b-tree reader over one fork: key search plus ordered leaf iteration.

    keys are handed to callers without their 2 byte length prefix.
    """

    def __init__(self, vol: Volume, fork: Fork, file_id: int, fork_type: int) -> None:
        self._data = vol.read_fork(fork, file_id, fork_type)
        _depth, self._root, _recs, self._first_leaf, _last = struct.unpack_from(">HIIII", self._data, 14)
        self._node_size = struct.unpack_from(">H", self._data, 14 + 18)[0]

    def _node(self, index: int) -> bytes:
        off = index * self._node_size
        return self._data[off:off + self._node_size]

    def _records(self, node: bytes) -> list[tuple[bytes, bytes]]:
        count = struct.unpack_from(">H", node, 10)[0]
        offs = [struct.unpack_from(">H", node, self._node_size - 2 * (i + 1))[0] for i in range(count + 1)]
        out = []
        for i in range(count):
            rec = node[offs[i]:offs[i + 1]]
            key_end = 2 + struct.unpack_from(">H", rec, 0)[0]
            # record bodies start on an even offset after the key
            out.append((rec[2:key_end], rec[key_end + (key_end & 1):]))
        return out

    def leaves(self) -> Iterator[tuple[bytes, bytes]]:
        idx = self._first_leaf
        while idx:
            node = self._node(idx)
            yield from self._records(node)
            idx = struct.unpack_from(">I", node, 0)[0]

    def _descend(self, target: bytes, cmp: Compare) -> bytes | None:
        """returns the leaf node that holds the greatest key not above the target."""
        if not self._root:
            return None
        idx = self._root
        while True:
            node = self._node(idx)
            if struct.unpack_from(">b", node, 8)[0] == NODE_LEAF:
                return node
            recs = self._records(node)
            pick = recs[0]
            for rec in recs:
                if cmp(rec[0], target) > 0:
                    break
                pick = rec
            idx = struct.unpack_from(">I", pick[1], 0)[0]

    def find(self, target: bytes, cmp: Compare) -> tuple[bytes, bytes] | None:
        node = self._descend(target, cmp)
        if node is None:
            return None
        for key, rec in self._records(node):
            if cmp(key, target) == 0:
                return key, rec
        return None

    def locate(self, target: bytes, cmp: Compare) -> tuple[int, int, int] | None:
        """returns (node index, node size, record index) of an exact key match."""
        if not self._root:
            return None
        idx = self._root
        while True:
            node = self._node(idx)
            if struct.unpack_from(">b", node, 8)[0] == NODE_LEAF:
                break
            pick = None
            for rec in self._records(node):
                if cmp(rec[0], target) > 0:
                    break
                pick = rec
            if pick is None:
                return None
            idx = struct.unpack_from(">I", pick[1], 0)[0]
        for i, (key, _rec) in enumerate(self._records(node)):
            if cmp(key, target) == 0:
                return idx, self._node_size, i
        return None

    def leaves_from(self, target: bytes, cmp: Compare) -> Iterator[tuple[bytes, bytes]]:
        node = self._descend(target, cmp)
        while node is not None:
            for key, rec in self._records(node):
                if cmp(key, target) >= 0:
                    yield key, rec
            link = struct.unpack_from(">I", node, 0)[0]
            node = self._node(link) if link else None
