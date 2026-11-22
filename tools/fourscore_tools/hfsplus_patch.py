"""in place edits of small compressed files on an existing hfs+ image.

ios 5 stores most system files as decmpfs. a file small enough to be stored inline lives
entirely in the com.apple.decmpfs attribute record inside the attributes b-tree, so
changing it means rewriting one record in one leaf node. the catalog entry is untouched
because a compressed file keeps a zero sized data fork.
"""

from __future__ import annotations

import struct
import zlib

from . import hfsplus

# offsets inside a decmpfs attribute value: magic, type, uncompressed size, then the payload
DECMPFS_HEADER_BYTES = 16
# inline values above this size do not fit a node record comfortably and are not used by the system
MAX_INLINE_BYTES = 3800
RAW_MARKER = b"\x0f"
NODE_DESC_BYTES = 14
ATTR_REC_HEADER_BYTES = 16

FSTAB_PATH = "/etc/fstab"
# the ios 5 kernel names the lwvm children disk0s1s1 and disk0s1s2, the shipped fstab uses ios 4 names
FSTAB_RENAMES = (("/dev/disk0s1 ", "/dev/disk0s1s1 "), ("/dev/disk0s2 ", "/dev/disk0s1s2 "))


def encode_decmpfs_inline(content: bytes) -> bytes:
    """the attribute value for a small file: header plus zlib data, or a raw marker when that is smaller."""
    packed = zlib.compress(content, 9)
    if len(packed) > len(content):
        packed = RAW_MARKER + content
    return struct.pack("<IIQ", hfsplus.DECMPFS_MAGIC, hfsplus.DECMPFS_ZLIB_INLINE, len(content)) + packed


def _rewrite_leaf(node: bytes, index: int, new_value: bytes) -> bytes:
    """returns node with the inline attribute record at index carrying new_value."""
    size = len(node)
    count = struct.unpack_from(">H", node, 10)[0]
    offs = [struct.unpack_from(">H", node, size - 2 * (i + 1))[0] for i in range(count + 1)]
    old = node[offs[index]:offs[index + 1]]
    key_end = 2 + struct.unpack_from(">H", old, 0)[0]
    body_start = key_end + (key_end & 1)
    if struct.unpack_from(">I", old, body_start)[0] != hfsplus.ATTR_INLINE:
        raise hfsplus.HfsError("attribute is not stored inline")
    # keep the key and the two reserved words, then the new size and value
    new = old[:body_start + 12] + struct.pack(">I", len(new_value)) + new_value
    new += b"\0" * (len(new) & 1)
    delta = len(new) - len(old)
    free = size - 2 * (count + 1) - offs[count]
    if delta > free:
        raise hfsplus.HfsError(f"attribute leaf has {free} free bytes, the edit needs {delta}")
    out = bytearray(size)
    out[:NODE_DESC_BYTES] = node[:NODE_DESC_BYTES]
    cursor = NODE_DESC_BYTES
    new_offs = []
    for i in range(count):
        new_offs.append(cursor)
        rec = new if i == index else node[offs[i]:offs[i + 1]]
        out[cursor:cursor + len(rec)] = rec
        cursor += len(rec)
    new_offs.append(cursor)
    for i, value in enumerate(new_offs):
        struct.pack_into(">H", out, size - 2 * (i + 1), value)
    return bytes(out)


def replace_inline_decmpfs(image_path: str, file_path: str, content: bytes) -> None:
    """replaces the content of an inline compressed file, leaving every other byte of the image alone."""
    if len(content) > MAX_INLINE_BYTES:
        raise hfsplus.HfsError("content too large for an inline decmpfs attribute")
    with hfsplus.Volume(image_path) as vol:
        entry = vol.resolve(file_path, follow_final_symlink=True)
        located = vol.attr_leaf(entry.cnid, hfsplus.DECMPFS_ATTR)
        if located is None:
            raise hfsplus.HfsError(f"{file_path} has no decmpfs attribute, only inline compressed files are supported")
        node_index, node_size, record_index = located
        offset = vol.fork_image_offset(vol.attrs_fork, hfsplus.ATTRIBUTES_FILE_ID, hfsplus.FORK_DATA,
                                       node_index * node_size)
    with open(image_path, "r+b") as img:
        img.seek(offset)
        node = img.read(node_size)
        patched = _rewrite_leaf(node, record_index, encode_decmpfs_inline(content))
        img.seek(offset)
        img.write(patched)


def rewrite_fstab(image_path: str) -> str:
    """points the shipped fstab at the device names this kernel uses, returns the new text."""
    with hfsplus.Volume(image_path) as vol:
        text = vol.read_file(vol.resolve(FSTAB_PATH, follow_final_symlink=True)).decode("utf-8")
    new = text
    for old_name, new_name in FSTAB_RENAMES:
        new = new.replace(old_name, new_name)
    if new != text:
        replace_inline_decmpfs(image_path, FSTAB_PATH, new.encode("utf-8"))
    return new
