"""apple complzss container used by ios 5 kernelcaches.

the decoder mirrors the classic okumura lzss variant apple ships in xnu
(n=4096, f=18, threshold=2, ring buffer prefilled with spaces), so the ring
start offset and fill byte must match exactly or back references go wrong.
"""

from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass

COMP_MAGIC = b"comp"
LZSS_MAGIC = b"lzss"
HEADER_SIZE = 0x180

_N = 4096
_F = 18
_THRESHOLD = 2


class LzssError(ValueError):
    """raised for malformed or corrupt complzss data."""


@dataclass(frozen=True)
class CompHeader:
    adler32: int
    uncompressed_size: int
    compressed_size: int


def is_complzss(blob: bytes) -> bool:
    return blob[0:4] == COMP_MAGIC and blob[4:8] == LZSS_MAGIC


def parse_header(blob: bytes) -> CompHeader:
    if not is_complzss(blob):
        raise LzssError("missing complzss magic")
    if len(blob) < HEADER_SIZE:
        raise LzssError("complzss header truncated")
    adler, usize, csize = struct.unpack_from(">III", blob, 8)
    return CompHeader(adler, usize, csize)


def decompress_raw(src: bytes, expected_size: int) -> bytes:
    ring = bytearray(b" " * (_N - _F) + b"\x00" * _F)
    r = _N - _F
    out = bytearray()
    i = 0
    n = len(src)
    flags = 0
    while i < n and len(out) < expected_size:
        flags >>= 1
        if not flags & 0x100:
            flags = src[i] | 0xFF00
            i += 1
            if i >= n:
                break
        if flags & 1:
            c = src[i]
            i += 1
            out.append(c)
            ring[r] = c
            r = (r + 1) & (_N - 1)
        else:
            if i + 1 >= n:
                break
            lo, hi = src[i], src[i + 1]
            i += 2
            pos = lo | ((hi & 0xF0) << 4)
            length = (hi & 0x0F) + _THRESHOLD
            for k in range(length + 1):
                c = ring[(pos + k) & (_N - 1)]
                out.append(c)
                ring[r] = c
                r = (r + 1) & (_N - 1)
    return bytes(out[:expected_size])


def decompress(blob: bytes, verify: bool = True) -> bytes:
    hdr = parse_header(blob)
    payload = blob[HEADER_SIZE : HEADER_SIZE + hdr.compressed_size]
    if len(payload) < hdr.compressed_size:
        raise LzssError("compressed payload truncated")
    out = decompress_raw(payload, hdr.uncompressed_size)
    if len(out) != hdr.uncompressed_size:
        raise LzssError(f"decompressed {len(out)} bytes, header says {hdr.uncompressed_size}")
    if verify and zlib.adler32(out) != hdr.adler32:
        raise LzssError("adler32 mismatch, wrong key or corrupt payload")
    return out


def wrap_literals(data: bytes) -> bytes:
    """builds a valid complzss blob using literals only; used to make test fixtures."""
    body = bytearray()
    for start in range(0, len(data), 8):
        chunk = data[start : start + 8]
        body.append((1 << len(chunk)) - 1)
        body += chunk
    hdr = COMP_MAGIC + LZSS_MAGIC + struct.pack(">IIII", zlib.adler32(data), len(data), len(body), 1)
    return hdr + b"\x00" * (HEADER_SIZE - len(hdr)) + bytes(body)
