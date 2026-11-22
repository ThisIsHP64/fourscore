"""turns the encrypted root filesystem dmg of an ipsw into a raw hfs+ image.

two layers: an encrcdsa (vfdecrypt) container with per block aes-cbc, then a udif
disk image whose chunks are zlib, bzip2, raw or zero. both are plain data formats,
so this stays in the standard library plus the aes primitive already in use.
"""

from __future__ import annotations

import bz2
import hashlib
import hmac
import plistlib
import struct
import zlib
from dataclasses import dataclass
from typing import IO

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

VF_SIGNATURE = b"encrcdsa"
VF_HEADER_BYTES = 0x48
AES_KEY_BYTES = 16
HMAC_KEY_BYTES = 20
SECTOR = 512
KOLY_BYTES = 512
MISH_HEADER_BYTES = 204
MISH_CHUNK_BYTES = 40
MAX_BLOCK_BYTES = 1 << 20

CHUNK_ZERO = 0x00000000
CHUNK_RAW = 0x00000001
CHUNK_IGNORE = 0x00000002
CHUNK_ZLIB = 0x80000005
CHUNK_BZ2 = 0x80000006
CHUNK_COMMENT = 0x7FFFFFFE
CHUNK_END = 0xFFFFFFFF


class RootfsError(ValueError):
    """raised for malformed containers or a wrong key."""


@dataclass(frozen=True)
class VfHeader:
    block_size: int
    data_size: int
    data_offset: int


def parse_vf_header(buf: bytes) -> VfHeader:
    if len(buf) < VF_HEADER_BYTES or buf[:8] != VF_SIGNATURE:
        raise RootfsError("not an encrcdsa container")
    version = struct.unpack_from(">I", buf, 8)[0]
    if version != 2:
        raise RootfsError(f"unsupported encrcdsa version {version}")
    block_size = struct.unpack_from(">I", buf, 0x34)[0]
    data_size, data_offset = struct.unpack_from(">QQ", buf, 0x38)
    if not 16 <= block_size <= MAX_BLOCK_BYTES or block_size % 16:
        raise RootfsError(f"implausible block size {block_size}")
    return VfHeader(block_size, data_size, data_offset)


def vf_iv(hmac_key: bytes, block_no: int) -> bytes:
    """per block iv: hmac-sha1 of the big endian block number, cut to 16 bytes."""
    return hmac.new(hmac_key, struct.pack(">I", block_no), hashlib.sha1).digest()[:16]


def vf_decrypt(src: IO[bytes], dst: IO[bytes], key: bytes) -> int:
    """decrypts an encrcdsa container block by block into dst, returns the plain size."""
    if len(key) != AES_KEY_BYTES + HMAC_KEY_BYTES:
        raise RootfsError("vfdecrypt key must be 36 bytes (aes key then hmac key)")
    aes_key, hmac_key = key[:AES_KEY_BYTES], key[AES_KEY_BYTES:]
    hdr = parse_vf_header(src.read(VF_HEADER_BYTES))
    src.seek(hdr.data_offset)
    remaining = hdr.data_size
    block_no = 0
    while remaining > 0:
        cipher = src.read(hdr.block_size)
        if len(cipher) < min(hdr.block_size, remaining + (-remaining % 16)):
            raise RootfsError("container ends before its declared data size")
        usable = len(cipher) - len(cipher) % 16
        dec = Cipher(algorithms.AES(aes_key), modes.CBC(vf_iv(hmac_key, block_no))).decryptor()
        plain = dec.update(cipher[:usable]) + dec.finalize()
        dst.write(plain[:remaining])
        remaining -= len(plain)
        block_no += 1
    return hdr.data_size


@dataclass(frozen=True)
class Chunk:
    kind: int
    sector: int
    sectors: int
    offset: int
    length: int


def _read_koly(src: IO[bytes]) -> tuple[int, int]:
    """returns (xml offset, xml length) from the trailer, which is the last 512 bytes."""
    src.seek(0, 2)
    size = src.tell()
    if size < KOLY_BYTES:
        raise RootfsError("image shorter than a udif trailer")
    src.seek(size - KOLY_BYTES)
    koly = src.read(KOLY_BYTES)
    if koly[:4] != b"koly":
        raise RootfsError("no udif trailer")
    xml_offset, xml_length = struct.unpack_from(">QQ", koly, 0xD8)
    if xml_offset + xml_length > size:
        raise RootfsError("udif plist lies outside the image")
    return xml_offset, xml_length


def parse_mish(blob: bytes) -> tuple[int, list[Chunk]]:
    """returns (first sector, chunks) of one blkx table."""
    if blob[:4] != b"mish":
        raise RootfsError("bad blkx table")
    first_sector = struct.unpack_from(">Q", blob, 8)[0]
    count = struct.unpack_from(">I", blob, 200)[0]
    if MISH_HEADER_BYTES + count * MISH_CHUNK_BYTES > len(blob):
        raise RootfsError("blkx table truncated")
    chunks = []
    for i in range(count):
        kind, _comment, sector, sectors, offset, length = struct.unpack_from(
            ">IIQQQQ", blob, MISH_HEADER_BYTES + i * MISH_CHUNK_BYTES)
        chunks.append(Chunk(kind, sector, sectors, offset, length))
    return first_sector, chunks


def _blkx_tables(src: IO[bytes]) -> list[tuple[str, bytes]]:
    xml_offset, xml_length = _read_koly(src)
    src.seek(xml_offset)
    doc = plistlib.loads(src.read(xml_length))
    tables = []
    for entry in doc["resource-fork"]["blkx"]:
        tables.append((str(entry.get("Name", "")), bytes(entry["Data"])))
    return tables


def udif_extract(src: IO[bytes], dst: IO[bytes]) -> int:
    """writes the hfs partition of a udif image to dst and returns its size in bytes.

    iphone root filesystems carry a single hfs table, but the partition map and
    driver tables of a full disk image are skipped by choosing the largest one.
    """
    tables = _blkx_tables(src)
    if not tables:
        raise RootfsError("udif image has no blkx tables")
    parsed = [(name, *parse_mish(blob)) for name, blob in tables]
    _name, _first, chunks = max(parsed, key=lambda t: sum(c.sectors for c in t[2]))
    total = 0
    for chunk in chunks:
        if chunk.kind in (CHUNK_COMMENT, CHUNK_END):
            continue
        want = chunk.sectors * SECTOR
        if chunk.kind in (CHUNK_ZERO, CHUNK_IGNORE):
            data = bytes(want)
        else:
            src.seek(chunk.offset)
            raw = src.read(chunk.length)
            if len(raw) != chunk.length:
                raise RootfsError("chunk data beyond end of image")
            if chunk.kind == CHUNK_RAW:
                data = raw
            elif chunk.kind == CHUNK_ZLIB:
                data = zlib.decompress(raw)
            elif chunk.kind == CHUNK_BZ2:
                data = bz2.decompress(raw)
            else:
                raise RootfsError(f"unknown udif chunk type {chunk.kind:#x}")
        if len(data) != want:
            raise RootfsError("chunk expands to the wrong size")
        if chunk.sector * SECTOR != total:
            raise RootfsError("udif chunks are not contiguous")
        dst.write(data)
        total += want
    return total
