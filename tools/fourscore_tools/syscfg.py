"""system configuration ("syscfg") blob stored in the DEVICEUNIQUEINFO special page.

the kernel's AppleNANDLegacyFTL reads it for region 1 and hands the raw bytes to userland
(lockdownd, MobileGestalt), so it only has to be a well formed table: a six word header
followed by 20 byte entries made of a reversed four character tag and 16 bytes of data.
the header layout is pinned by the lookup in the dyld cache (libsyscfg style, seen crashing lockdownd with
SIGSEGV when the count was read from the wrong word): the entry count is the word at +0x14, the first
entry starts at +0x18 and each lookup compares the tag word against entries 20 bytes apart.
"""

from __future__ import annotations

import struct

MAGIC = 0x53436667  # "SCfg" as a little endian word, so the bytes on flash read "gfCS"
HEADER_BYTES = 0x18
ENTRY_BYTES = 20
DATA_BYTES = 16
VERSION = 1
# the kernel reads a 0x2000 byte region, the special page payload length carries the real size
MAX_BYTES = 0x2000

DEFAULT_ENTRIES: tuple[tuple[str, bytes], ...] = (
    ("SrNm", b"FOURSCORE001"),
    ("Mod#", b"MC603"),
    ("Regn", b"LL/A"),
    ("WMac", bytes.fromhex("02466f757200")),
    ("BMac", bytes.fromhex("02466f757201")),
)


class SyscfgError(ValueError):
    """raised when an entry does not fit the fixed entry layout."""


def build_syscfg(entries: tuple[tuple[str, bytes], ...] = DEFAULT_ENTRIES) -> bytes:
    """serialises entries into the syscfg table."""
    body = bytearray()
    for tag, data in entries:
        if len(tag) != 4 or not tag.isascii():
            raise SyscfgError(f"syscfg tag must be four ascii characters, got {tag!r}")
        if len(data) > DATA_BYTES:
            raise SyscfgError(f"syscfg entry {tag} holds {len(data)} bytes, at most {DATA_BYTES}")
        body += tag.encode()[::-1] + data.ljust(DATA_BYTES, b"\x00")
    size = HEADER_BYTES + len(body)
    if size > MAX_BYTES:
        raise SyscfgError(f"syscfg table of {size} bytes exceeds the {MAX_BYTES} byte region")
    header = struct.pack("<6I", MAGIC, size, VERSION, 0, 0, len(entries))
    return header + bytes(body)


def parse_syscfg(blob: bytes) -> dict[str, bytes]:
    """reads the entries back, used by the tests and for sanity checks of built images."""
    if len(blob) < HEADER_BYTES:
        raise SyscfgError("syscfg blob shorter than its header")
    magic, size, _version, _unused0, _unused1, count = struct.unpack_from("<6I", blob, 0)
    if magic != MAGIC:
        raise SyscfgError(f"bad syscfg magic 0x{magic:08x}")
    if size > len(blob) or HEADER_BYTES + count * ENTRY_BYTES > size:
        raise SyscfgError("syscfg size or entry count exceeds the blob")
    out: dict[str, bytes] = {}
    for i in range(count):
        off = HEADER_BYTES + i * ENTRY_BYTES
        out[blob[off:off + 4][::-1].decode()] = blob[off + 4:off + ENTRY_BYTES]
    return out
