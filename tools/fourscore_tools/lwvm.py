"""lwvm volume layout that the ios 5 boot chain finds at logical page 0 (docs/nand-a4.md section 7).

chunk 0 holds the 4 KiB header, then the system partition, then the data
partition. every chunk is a power of two sized slice of the logical page space.
"""

from __future__ import annotations

import os
import struct
import uuid
import zlib
from dataclasses import dataclass
from pathlib import Path

from .nandimg import PAGE_BYTES
from .yaftl import EXPORTED_PAGES

LWVM_MAGIC = bytes.fromhex("6a9088cf8afd630ae351e24887e0b98b")
GUID_SYSTEM = bytes.fromhex("005346480000aa11aa1100306543ecac")
GUID_DATA = bytes.fromhex("00464d450000aa11aa1100306543ecac")
HEADER_BYTES = 0x1000
RECORD_OFFSET = 0x200
RECORD_BYTES = 128
MAX_PARTITIONS = 12
CHUNK_TABLE_OFFSET = 0x800
CHUNK_SLOTS = 1024
# chunk map markers the kernel validates: slot 0 is the header, unmapped chunks inside the media are
# free, and every slot past the media chunk count must carry the beyond-media marker
CHUNK_HEADER = 0xF000
CHUNK_FREE = 0xF111
CHUNK_BEYOND_MEDIA = 0xF3FF
NAME_BYTES = 0x48
# the kernel caps every partition end at the media chunk count minus 8 (measured 926 of 934)
TAIL_RESERVED_CHUNKS = 8


class LwvmError(ValueError):
    """raised when the partitions do not fit the chunk table."""


@dataclass(frozen=True)
class LwvmPartition:
    name: str
    type_guid: bytes
    chunks: int


def range_shift(media_size: int) -> int:
    """log2 of the chunk size: 32 minus the leading zeros of (size - 1) >> 10."""
    return ((media_size - 1) >> 10).bit_length()


DEFAULT_SYSTEM_CHUNKS = 64


def system_chunks_for(image_bytes: int, media_size: int = EXPORTED_PAGES * PAGE_BYTES) -> int:
    """chunks a system partition needs for an image, never fewer than the stock partition's 64."""
    chunk_bytes = 1 << range_shift(media_size)
    return max(DEFAULT_SYSTEM_CHUNKS, -(-image_bytes // chunk_bytes))


def _guid(name: str) -> bytes:
    # stable per partition identity without any host specific input
    return uuid.uuid5(uuid.NAMESPACE_OID, f"fourscore-lwvm-{name}").bytes


def build_header(media_size: int, parts: list[LwvmPartition]) -> bytes:
    """builds the 4096 byte header; partition i owns the chunks right after its predecessor."""
    if not 1 <= len(parts) <= MAX_PARTITIONS:
        raise LwvmError("partition count out of range")
    chunk_bytes = 1 << range_shift(media_size)
    total_chunks = media_size // chunk_bytes
    used = 1 + sum(p.chunks for p in parts)
    if used > min(total_chunks, CHUNK_SLOTS):
        raise LwvmError(f"{used} chunks needed, the volume has {min(total_chunks, CHUNK_SLOTS)}")
    buf = bytearray(HEADER_BYTES)
    buf[0:16] = LWVM_MAGIC
    buf[0x10:0x20] = _guid("volume")
    struct.pack_into("<QI", buf, 0x20, media_size, len(parts))
    chunks = [CHUNK_FREE if i < total_chunks else CHUNK_BEYOND_MEDIA for i in range(CHUNK_SLOTS)]
    chunks[0] = CHUNK_HEADER
    slot = 1
    for index, part in enumerate(parts):
        size = part.chunks * chunk_bytes
        name = part.name.encode("utf-16-le")
        if len(name) > NAME_BYTES:
            raise LwvmError(f"partition name too long: {part.name}")
        rec = bytearray(RECORD_BYTES)
        rec[0:16] = part.type_guid
        rec[16:32] = _guid(part.name)
        # begin and end are media offsets, the kernel wants them chunk aligned and at or above chunk 1
        struct.pack_into("<QQQ", rec, 32, slot * chunk_bytes, slot * chunk_bytes + size, 0)
        rec[56:56 + len(name)] = name
        off = RECORD_OFFSET + index * RECORD_BYTES
        buf[off:off + RECORD_BYTES] = rec
        for j in range(part.chunks):
            chunks[slot + j] = (index << 12) | j
        slot += part.chunks
    struct.pack_into(f"<{CHUNK_SLOTS}H", buf, CHUNK_TABLE_OFFSET, *chunks)
    struct.pack_into("<I", buf, 0x2C, zlib.crc32(bytes(buf)) & 0xFFFFFFFF)
    return bytes(buf)


class LwvmSource:
    """logical pages of a volume holding a system image and a data partition.

    the header chunk and the system chunks are always served. a data image, when given,
    is served from the start of the data partition; everything past it stays unmapped
    in the ftl and reads as empty, so a small formatted volume costs only its own pages.
    """

    def __init__(self, system_image: Path, media_size: int = EXPORTED_PAGES * PAGE_BYTES,
                 system_chunks: int = DEFAULT_SYSTEM_CHUNKS, data_image: Path | None = None) -> None:
        self._path = system_image
        self._size = system_image.stat().st_size
        chunk_bytes = 1 << range_shift(media_size)
        usable_chunks = media_size // chunk_bytes - TAIL_RESERVED_CHUNKS
        self._chunk_pages = chunk_bytes // PAGE_BYTES
        if self._size > system_chunks * chunk_bytes:
            raise LwvmError("system image does not fit its partition")
        if usable_chunks < 2 + system_chunks:
            raise LwvmError("media too small for the system partition and a data partition")
        # the header carries the exact media size, the kernel rejects any other value
        self.header = build_header(media_size, [
            LwvmPartition("system", GUID_SYSTEM, system_chunks),
            LwvmPartition("data", GUID_DATA, usable_chunks - 1 - system_chunks),
        ])
        self._data_start = (1 + system_chunks) * self._chunk_pages
        self._pages = self._data_start
        self._data_size = 0
        self._data_fd = -1
        if data_image is not None:
            data_chunks = usable_chunks - 1 - system_chunks
            self._data_size = data_image.stat().st_size
            if self._data_size > data_chunks * chunk_bytes:
                raise LwvmError("data image does not fit its partition")
            self._pages += (self._data_size + PAGE_BYTES - 1) // PAGE_BYTES
            self._data_fd = os.open(data_image, os.O_RDONLY)
        self._fd = os.open(system_image, os.O_RDONLY)

    def __len__(self) -> int:
        return self._pages

    def close(self) -> None:
        if self._fd >= 0:
            os.close(self._fd)
            self._fd = -1
        if self._data_fd >= 0:
            os.close(self._data_fd)
            self._data_fd = -1

    def page(self, lpn: int) -> bytes:
        if not 0 <= lpn < self._pages:
            raise LwvmError(f"logical page {lpn} outside the served range")
        if lpn >= self._data_start:
            return os.pread(self._data_fd, PAGE_BYTES, (lpn - self._data_start) * PAGE_BYTES).ljust(PAGE_BYTES, b"\x00")
        if lpn == 0:
            return self.header.ljust(PAGE_BYTES, b"\x00")
        if lpn < self._chunk_pages:
            return bytes(PAGE_BYTES)
        offset = (lpn - self._chunk_pages) * PAGE_BYTES
        if offset >= self._size:
            return bytes(PAGE_BYTES)
        return os.pread(self._fd, PAGE_BYTES, offset).ljust(PAGE_BYTES, b"\x00")
