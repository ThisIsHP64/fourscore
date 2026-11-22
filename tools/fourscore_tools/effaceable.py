"""effaceable storage units, the "plog" lockers that hold the keystore wipe keys.

a unit is 0x400 raw bytes in a boot page of the plog partition: a 0x40 byte header whose two
16 byte halves xor to 'ecaF' + 1 + 1 + 0, a generation, a crc32, then up to 960 bytes of
lockers. layout and the crc chain follow the iphone-dataprotection reference
(keystore/effaceable.py, nand.py findLockersUnit) and openiboot h2fmi.h (a4).
"""

from __future__ import annotations

import os
import struct
import zlib
from dataclasses import dataclass

UNIT_BYTES = 0x400
HEADER_BYTES = 0x40
LOCKER_AREA_BYTES = UNIT_BYTES - HEADER_BYTES
LOCKER_MAGIC = b"kL"
BAG1_MAGIC = 0x42414731
BAG1_LOCKER_BYTES = 4 + 16 + 32
# the header halves xor to this, openiboot h2fmi.h
_HEADER_XOR = b"ecaF" + struct.pack("<III", 1, 1, 0)


class EffaceableError(ValueError):
    """raised when lockers do not fit or a unit is malformed."""


@dataclass(frozen=True)
class Locker:
    tag: str
    data: bytes


def _tag_bytes(tag: str) -> bytes:
    raw = tag.encode("ascii")
    if len(raw) != 4:
        raise EffaceableError(f"locker tag must be 4 characters: {tag}")
    # the tag is a little endian multi character constant, so the name is stored reversed
    return raw[::-1]


def bag1_locker_data(iv: bytes, key: bytes) -> bytes:
    """52 byte payload of the BAG1 locker: the id word, the iv and the aes 256 key."""
    if len(iv) != 16 or len(key) != 32:
        raise EffaceableError("BAG1 needs a 16 byte iv and a 32 byte key")
    return struct.pack("<I", BAG1_MAGIC) + iv + key


def pack_lockers(lockers: list[Locker]) -> bytes:
    """serializes lockers followed by the DONE sentinel, padded with 0xff to the locker area."""
    out = bytearray()
    for item in lockers + [Locker("DONE", b"")]:
        if len(item.data) > 0xFFFF:
            raise EffaceableError(f"locker {item.tag} is too large")
        out += LOCKER_MAGIC + struct.pack("<H", len(item.data)) + _tag_bytes(item.tag) + item.data
    if len(out) > LOCKER_AREA_BYTES:
        raise EffaceableError(f"{len(out)} locker bytes exceed the {LOCKER_AREA_BYTES} byte area")
    return bytes(out).ljust(LOCKER_AREA_BYTES, b"\xff")


def build_unit(lockers: list[Locker], generation: int = 1, nonce: bytes | None = None) -> bytes:
    """builds a 0x400 byte effaceable unit. nonce is the random first header half (16 bytes)."""
    half = nonce if nonce is not None else os.urandom(16)
    if len(half) != 16:
        raise EffaceableError("header nonce must be 16 bytes")
    first = bytes(a ^ b for a, b in zip(_HEADER_XOR, half))
    body = pack_lockers(lockers)
    middle = bytes(0x38 - 0x20) + struct.pack("<I", generation)
    crc = zlib.crc32(body, zlib.crc32(middle, zlib.crc32(_HEADER_XOR))) & 0xFFFFFFFF
    header = first + half + middle + struct.pack("<I", crc)
    return header + body


def parse_unit(unit: bytes) -> tuple[int, dict[str, bytes]]:
    """returns (generation, lockers by tag) after checking the xor header and the crc."""
    if len(unit) < UNIT_BYTES:
        raise EffaceableError("effaceable unit is shorter than 0x400 bytes")
    xored = bytes(a ^ b for a, b in zip(unit[:16], unit[16:32]))
    if xored != _HEADER_XOR:
        raise EffaceableError("effaceable header does not decode to ecaF")
    generation, crc = struct.unpack_from("<II", unit, 0x38)
    body = unit[HEADER_BYTES:UNIT_BYTES]
    want = zlib.crc32(body, zlib.crc32(unit[0x20:0x3C], zlib.crc32(xored))) & 0xFFFFFFFF
    if want != crc:
        raise EffaceableError("effaceable crc mismatch")
    lockers: dict[str, bytes] = {}
    off = 0
    while off + 8 <= len(body):
        if body[off:off + 2] != LOCKER_MAGIC:
            raise EffaceableError("bad locker magic")
        length = struct.unpack_from("<H", body, off + 2)[0]
        tag = body[off + 4:off + 8][::-1].decode("ascii")
        if tag == "DONE":
            break
        lockers[tag] = body[off + 8:off + 8 + length]
        off += 8 + length
    else:
        raise EffaceableError("lockers are not terminated by DONE")
    return generation, lockers
