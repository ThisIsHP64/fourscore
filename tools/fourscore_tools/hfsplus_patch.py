"""in place edits of small compressed files on an existing hfs+ image.

ios 5 stores most system files as decmpfs. a file small enough to be stored inline lives
entirely in the com.apple.decmpfs attribute record inside the attributes b-tree, so
changing it means rewriting one record in one leaf node. the catalog entry is untouched
because a compressed file keeps a zero sized data fork.
"""

from __future__ import annotations

import plistlib
import struct
import zlib
from typing import BinaryIO

from . import hfsplus

# offsets inside a decmpfs attribute value: magic, type, uncompressed size, then the payload
DECMPFS_HEADER_BYTES = 16
# inline values above this size do not fit a node record comfortably and are not used by the system
MAX_INLINE_BYTES = 3800
RAW_MARKER = b"\x0f"
NODE_DESC_BYTES = 14
ATTR_REC_HEADER_BYTES = 16

FSTAB_PATH = "/etc/fstab"
SPRINGBOARD_JOB_PATH = "/System/Library/LaunchDaemons/com.apple.SpringBoard.plist"
LAUNCH_DAEMONS_DIR = "/System/Library/LaunchDaemons"
# the ios 5 kernel names the lwvm children disk0s1s1 and disk0s1s2, the shipped fstab uses ios 4 names
FSTAB_RENAMES = (("/dev/disk0s1 ", "/dev/disk0s1s1 "), ("/dev/disk0s2 ", "/dev/disk0s1s2 "))


def encode_decmpfs_inline(content: bytes) -> bytes:
    """the attribute value for a small file: header plus zlib data, or a raw marker when that is smaller."""
    packed = zlib.compress(content, 9)
    if len(packed) > len(content):
        packed = RAW_MARKER + content
    return struct.pack("<IIQ", hfsplus.DECMPFS_MAGIC, hfsplus.DECMPFS_ZLIB_INLINE, len(content)) + packed


def encode_decmpfs_smallest(content: bytes) -> bytes:
    """like encode_decmpfs_inline, but spends time on other deflate settings to save the last few bytes."""
    best = encode_decmpfs_inline(content)
    header = best[:struct.calcsize("<IIQ")]
    for level in range(1, 10):
        for mem_level in range(1, 10):
            for strategy in (zlib.Z_DEFAULT_STRATEGY, zlib.Z_FILTERED):
                packer = zlib.compressobj(level, zlib.DEFLATED, zlib.MAX_WBITS, mem_level, strategy)
                candidate = header + packer.compress(content) + packer.flush()
                best = min(best, candidate, key=len)
    return best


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
        try:
            patched = _rewrite_leaf(node, record_index, encode_decmpfs_inline(content))
        except hfsplus.HfsError:
            # some leaves of the shipped volumes are full to a few bytes
            patched = _rewrite_leaf(node, record_index, encode_decmpfs_smallest(content))
        img.seek(offset)
        img.write(patched)


def _write_fork_bytes(img: BinaryIO, vol: hfsplus.Volume, entry: hfsplus.Entry, fork_type: int,
                      offset: int, data: bytes) -> None:
    """writes bytes at a fork offset, block by block, because consecutive fork blocks need not be adjacent."""
    fork = entry.data if fork_type == hfsplus.FORK_DATA else entry.rsrc
    if fork is None:
        raise hfsplus.HfsError(f"{entry.name} has no such fork")
    done = 0
    while done < len(data):
        pos = offset + done
        room = vol.block_size - pos % vol.block_size
        piece = data[done:done + room]
        img.seek(vol.fork_image_offset(fork, entry.cnid, fork_type, pos))
        img.write(piece)
        done += len(piece)


def _recompress_to_fit(block: bytes, limit: int) -> bytes:
    """compresses a decmpfs block so it fits the space of the stream it replaces, raw storage when that fits."""
    best: bytes | None = None
    for level in (9, 8, 7, 6, 5, 4, 3, 2, 1):
        packed = zlib.compress(block, level)
        if best is None or len(packed) < len(best):
            best = packed
    if best is not None and len(best) <= limit:
        return best
    if len(block) + 1 <= limit:
        return b"\xff" + block
    raise hfsplus.HfsError(f"patched block needs {len(best or b'')} bytes, only {limit} are available")


def patch_file_bytes(image_path: str, file_path: str, offset: int, old: bytes, new: bytes) -> None:
    """replaces old with new at a file offset, keeping the file size and every unrelated byte of the image.

    plain files are written in place. an inline compressed file gets a new attribute value. a resource fork
    compressed file has only the touched 64 KB blocks recompressed into the space of their old streams, so the
    fork and the block table keep their layout. the old bytes must match, which guards against patching a file
    from a different build.
    """
    if len(old) != len(new) or not new:
        raise ValueError("old and new must be non empty and the same length")
    with hfsplus.Volume(image_path) as vol:
        entry = vol.resolve(file_path, follow_final_symlink=True)
        content = vol.read_file(entry)
        if offset < 0 or offset + len(old) > len(content):
            raise hfsplus.HfsError(f"{file_path}: patch range lies outside the file ({len(content)} bytes)")
        found = content[offset:offset + len(old)]
        if found != old:
            raise hfsplus.HfsError(f"{file_path}: expected {old.hex()} at 0x{offset:x}, found {found.hex()}")
        patched = content[:offset] + new + content[offset + len(new):]
        kind = vol.decmpfs_kind(entry)
        if kind not in (None, hfsplus.DECMPFS_ZLIB_INLINE, hfsplus.DECMPFS_ZLIB_RSRC):
            raise hfsplus.HfsError(f"{file_path}: unsupported decmpfs type {kind}")
        if kind == hfsplus.DECMPFS_ZLIB_RSRC:
            if entry.rsrc is None:
                raise hfsplus.HfsError(f"{file_path}: decmpfs resource fork missing")
            rsrc = vol.read_fork(entry.rsrc, entry.cnid, hfsplus.FORK_RESOURCE)
        if kind != hfsplus.DECMPFS_ZLIB_INLINE:
            with open(image_path, "r+b") as img:
                if kind is None:
                    _write_fork_bytes(img, vol, entry, hfsplus.FORK_DATA, offset, new)
                    return
                table = hfsplus.RSRC_TABLE_OFFSET
                first = offset // hfsplus.DECMPFS_BLOCK_BYTES
                last = (offset + len(new) - 1) // hfsplus.DECMPFS_BLOCK_BYTES
                for index in range(first, last + 1):
                    start = index * hfsplus.DECMPFS_BLOCK_BYTES
                    entry_at = table + 4 + index * 8
                    block_off, block_len = struct.unpack_from("<II", rsrc, entry_at)
                    if index + 1 < struct.unpack_from("<I", rsrc, table)[0]:
                        # an earlier patch may have made this stream shorter, and the space it left is still free
                        block_len = max(block_len, struct.unpack_from("<I", rsrc, entry_at + 8)[0] - block_off)
                    stream = _recompress_to_fit(patched[start:start + hfsplus.DECMPFS_BLOCK_BYTES], block_len)
                    _write_fork_bytes(img, vol, entry, hfsplus.FORK_RESOURCE, table + block_off, stream)
                    _write_fork_bytes(img, vol, entry, hfsplus.FORK_RESOURCE, entry_at + 4,
                                      struct.pack("<I", len(stream)))
            return
    # the inline case rewrites an attribute leaf, which opens the volume itself
    replace_inline_decmpfs(image_path, file_path, patched)


# configd's interfacenamer publishes its quiet state only after it finds a built in ethernet type interface (the
# wi-fi en0 on a real phone) for the platform uuid. without wi-fi the branch at vm 0x103fa skips the store update and
# commcenter waits forever in __waitForInterfaces; pointing it at the update call (vm 0x104b8) publishes *QUIET*
# without a platform uuid. file offset = vm - 0x1000. running a patched binary needs the code signing boot-args.
CONFIGD_PATH = "/usr/libexec/configd"
CONFIGD_QUIET_PATCH = (CONFIGD_PATH, 0xF3FA, bytes.fromhex("5fe0"), bytes.fromhex("5de0"))


def patch_configd_quiet_without_wifi(image_path: str) -> None:
    """lets configd announce iokit quiet when no built in network interface exists (no wi-fi model yet)."""
    path, offset, old, new = CONFIGD_QUIET_PATCH
    patch_file_bytes(image_path, path, offset, old, new)


def parse_file_patch(spec: str) -> tuple[str, int, bytes, bytes]:
    """parses PATH:OFFSET:OLDHEX:NEWHEX (offset in hex with or without 0x) into its parts."""
    parts = spec.rsplit(":", 3)
    if len(parts) != 4 or not parts[0].startswith("/"):
        raise ValueError(f"expected /PATH:OFFSET:OLDHEX:NEWHEX, got {spec!r}")
    path, off, old_hex, new_hex = parts
    old, new = bytes.fromhex(old_hex), bytes.fromhex(new_hex)
    if len(old) != len(new) or not new:
        raise ValueError(f"old and new bytes differ in length or are empty in {spec!r}")
    return path, int(off, 16), old, new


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


def set_job_keys(image_path: str, job_path: str, keys: dict[str, object]) -> dict[str, object]:
    """sets top level keys of a launchd job plist, returns the plist after the edit.

    the job plist is a small inline compressed binary plist, so the edit stays in one attribute leaf.
    an unchanged plist leaves the image alone.
    """
    with hfsplus.Volume(image_path) as vol:
        job = plistlib.loads(vol.read_file(vol.resolve(job_path, follow_final_symlink=True)))
    if all(job.get(name) == value for name, value in keys.items()):
        return dict(job)
    job.update(keys)
    replace_inline_decmpfs(image_path, job_path, plistlib.dumps(job, fmt=plistlib.FMT_BINARY))
    return dict(job)


def daemon_job_path(label: str) -> str:
    """returns the launchd job plist path of a daemon plist name such as com.apple.mediaserverd (usually the label)."""
    # a label with a slash or a dot only name could escape the daemons directory
    if not label or "/" in label or label.startswith("."):
        raise ValueError(f"not a launchd label: {label!r}")
    return f"{LAUNCH_DAEMONS_DIR}/{label}.plist"


def disable_daemon(image_path: str, label: str) -> None:
    """marks a launchd daemon job as disabled so launchd never starts it."""
    set_job_keys(image_path, daemon_job_path(label), {"Disabled": True})


def parse_job_program(spec: str) -> tuple[str, list[str]]:
    """splits LABEL:PROGRAM[:ARG...] into the plist name and the job's argument list."""
    label, _, rest = spec.partition(":")
    argv = rest.split(":")
    daemon_job_path(label)
    if not argv[0].startswith("/"):
        raise ValueError(f"a job program needs an absolute path, got {spec!r}")
    return label, argv


def set_job_program(image_path: str, label: str, argv: list[str]) -> None:
    """makes a launchd daemon job run another program that is already on the image."""
    with hfsplus.Volume(image_path) as vol:
        # a missing program would leave launchd restarting the job forever
        vol.resolve(argv[0], follow_final_symlink=True)
    set_job_keys(image_path, daemon_job_path(label), {"ProgramArguments": argv})


def parse_setting(spec: str) -> tuple[str, str]:
    """splits /PLIST:ID into the settings page's path and the id of one of its rows."""
    path, _, item_id = spec.partition(":")
    if not path.startswith("/") or not item_id:
        raise ValueError(f"expected /PLIST:ID, got {spec!r}")
    return path, item_id


def remove_setting(image_path: str, page_path: str, item_id: str) -> None:
    """takes the row with this id off a page of the settings app."""
    with hfsplus.Volume(image_path) as vol:
        page = plistlib.loads(vol.read_file(vol.resolve(page_path, follow_final_symlink=True)))
    kept = [item for item in page["items"] if item.get("id") != item_id]
    if len(kept) == len(page["items"]):
        raise hfsplus.HfsError(f"{page_path} has no row {item_id}")
    page["items"] = kept
    replace_inline_decmpfs(image_path, page_path, plistlib.dumps(page, fmt=plistlib.FMT_BINARY))


# a profiling daemon whose program (/Developer/usr/bin/shark) is not on the retail rootfs, so the job is free to reuse
BOOT_JOB_LABEL = "com.apple.sharktrace"


def set_boot_job(image_path: str, argv: list[str]) -> dict[str, object]:
    """turns the unused sharktrace launchd job into a one shot root job that runs argv at boot.

    the rootfs is full, so a new plist cannot be added; this job's plist is replaced whole (its keepalive
    path state and spawn type would otherwise linger). output goes to the uart console.
    """
    if not argv or not argv[0].startswith("/"):
        raise ValueError(f"the boot job needs an absolute program path, got {argv!r}")
    job: dict[str, object] = {
        "Label": BOOT_JOB_LABEL,
        "ProgramArguments": list(argv),
        "RunAtLoad": True,
        "UserName": "root",
        "StandardOutPath": "/dev/console",
        "StandardErrorPath": "/dev/console",
    }
    replace_inline_decmpfs(image_path, daemon_job_path(BOOT_JOB_LABEL), plistlib.dumps(job, fmt=plistlib.FMT_BINARY))
    return job


def set_job_environment(image_path: str, job_path: str, variables: dict[str, str]) -> dict[str, str]:
    """merges variables into the EnvironmentVariables of a launchd job plist, returns the resulting table."""
    if not variables:
        return {}
    with hfsplus.Volume(image_path) as vol:
        current = plistlib.loads(vol.read_file(vol.resolve(job_path, follow_final_symlink=True)))
    env = dict(current.get("EnvironmentVariables", {}))
    env.update(variables)
    set_job_keys(image_path, job_path, {"EnvironmentVariables": env})
    return env
