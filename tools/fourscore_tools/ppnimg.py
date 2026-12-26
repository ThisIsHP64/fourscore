"""raw flash image of the emulated iphone 5: records, boot pages, and the flash partition table.

the layout must match qemu/hw/arm/s5l8950/fmi-ppn.c: one 16512 byte record per physical page (16384
data bytes, 64 metadata bytes, and a flag that tells erased, mlc, and slc pages apart). a page never
written is a hole in the file, which the emulator reports as erased. docs/iphone5/flash.md has the
formats and how they were found.
"""

from __future__ import annotations

import os
import struct
from dataclasses import dataclass, field
from pathlib import Path

from .nandimg import fletcher16

BUSES = 2
CAUS = 2
BANKS = BUSES * CAUS
BLOCKS = 1056
PAGES = 256
SLC_PAGES = 128
PAGE_BYTES = 16384
META_BYTES = 64
RECORD_BYTES = 16512
RECORD_META = PAGE_BYTES
RECORD_FLAG = PAGE_BYTES + META_BYTES
FLAG_ERASED, FLAG_MLC, FLAG_SLC = 0, 1, 2
IMAGE_BYTES = BANKS * BLOCKS * PAGES * RECORD_BYTES

BOOT_BYTES = 0x600
# a boot page crosses the bus as 1536 raw bytes, and the package takes the 16 after each KiB as metadata
_BOOT_SPLIT = 1024
_BOOT_META = 16


class PpnImageError(ValueError):
    """raised for an address outside the package, a payload that does not fit, or a malformed table."""


@dataclass(frozen=True)
class Page:
    slc: bool
    data: bytes
    meta: bytes


@dataclass
class PpnImage:
    """banks are numbered as the vfl does, the buses alternating first: bank n is on bus n & 1, cau n >> 1."""

    path: Path
    writable: bool = False
    _fd: int = field(init=False, default=-1)

    def __enter__(self) -> PpnImage:
        if self.writable:
            self._fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o644)
            os.ftruncate(self._fd, IMAGE_BYTES)
        else:
            self._fd = os.open(self.path, os.O_RDONLY)
            size = os.fstat(self._fd).st_size
            if size != IMAGE_BYTES:
                self.__exit__()
                raise PpnImageError(f"{self.path} has {size} bytes, a flash image has {IMAGE_BYTES}")
        return self

    def __exit__(self, *exc: object) -> None:
        if self._fd >= 0:
            os.close(self._fd)
            self._fd = -1

    @staticmethod
    def _offset(bank: int, block: int, page: int, slc: bool) -> int:
        if not (0 <= bank < BANKS and 0 <= block < BLOCKS and 0 <= page < (SLC_PAGES if slc else PAGES)):
            raise PpnImageError(f"no page {page} in block {block} of bank {bank}")
        plane = (bank % BUSES) * CAUS + bank // BUSES
        return ((plane * BLOCKS + block) * PAGES + page) * RECORD_BYTES

    def write_page(self, bank: int, block: int, page: int, data: bytes, meta: bytes, slc: bool = False) -> None:
        if len(data) != PAGE_BYTES or len(meta) != META_BYTES:
            raise PpnImageError("a page takes 16384 data bytes and 64 metadata bytes")
        record = b"".join((data, meta, bytes((FLAG_SLC if slc else FLAG_MLC,)),
                           bytes(RECORD_BYTES - RECORD_FLAG - 1)))
        if os.pwrite(self._fd, record, self._offset(bank, block, page, slc)) != RECORD_BYTES:
            raise OSError(f"short write to {self.path}")

    def read_page(self, bank: int, block: int, page: int) -> Page | None:
        """the page, or None when it is erased."""
        record = os.pread(self._fd, RECORD_BYTES, self._offset(bank, block, page, False))
        if len(record) != RECORD_BYTES:
            raise OSError(f"short read from {self.path}")
        flag = record[RECORD_FLAG]
        if flag == FLAG_ERASED:
            return None
        if flag not in (FLAG_MLC, FLAG_SLC):
            raise PpnImageError(f"unknown record flag {flag}")
        return Page(flag == FLAG_SLC, record[:PAGE_BYTES], record[RECORD_META:RECORD_FLAG])

    def write_boot_page(self, bank: int, block: int, page: int, raw: bytes, slc: bool = False) -> None:
        if len(raw) > BOOT_BYTES:
            raise PpnImageError(f"a boot page holds {BOOT_BYTES} bytes")
        raw = raw.ljust(BOOT_BYTES, b"\xff")
        data = raw[:_BOOT_SPLIT] + raw[_BOOT_SPLIT + _BOOT_META:]
        self.write_page(bank, block, page, data.ljust(PAGE_BYTES, b"\xff"),
                        raw[_BOOT_SPLIT:_BOOT_SPLIT + _BOOT_META].ljust(META_BYTES, b"\xff"), slc)

    def read_boot_page(self, bank: int, block: int, page: int) -> bytes | None:
        found = self.read_page(bank, block, page)
        if found is None:
            return None
        return (found.data[:_BOOT_SPLIT] + found.meta[:_BOOT_META]
                + found.data[_BOOT_SPLIT:BOOT_BYTES - _BOOT_META])


PTAB_MAGIC = b"ndrG"
PTAB_MAJOR, PTAB_MINOR, PTAB_GENERATION = 1, 9, 2
PTAB_SLOTS = 32
SALT_BYTES = 12
_PLACES_AT, _GEOMETRY_AT, _CEMETERY_AT, _SPARES_AT, _SUBSTITUTES_AT, _ENTRIES_AT = (
    0x20, 0x200, 0x224, 0x250, 0x35C, 0x400)
# other places for boot blocks, as (chip enable, block) pairs after two counts
_BOOT_DEPTH, _BOOT_PLACES = 0x1E, 0x3B
_CEMETERY_GATE = 0xDEADCAFE
_CEMETERY_SUM, _SPARES_SUM, _SUBSTITUTES_SUM = 0x2A, 0x10A, 0x4A
_SPARE_SLOTS, _SUBSTITUTE_SLOTS = 64, 64
_LIST_AT = 0x0A
# a substitute names a spare by its index plus this, 0 stands for none
_SUBSTITUTE_BASE = 2
# in a block number of a chip enable, the cau is this bit
_CAU_SHIFT = 11
CE_BLOCKS = BLOCKS * CAUS
BOOT_COPIES = 2

FLAG_LISTED = 1
FLAG_SLICE = 2
FLAG_FILESYSTEM = 4
FLAG_SLC_BLOCKS = 0x100
FLAG_POOL = 8 | FLAG_SLC_BLOCKS
FLAG_FULL_PAGES = 0x200
FLAG_UNUSED = 0x80000000


@dataclass(frozen=True)
class Entry:
    """a slice starts at a block and has a depth in blocks; a pool has a width in blocks and a depth."""

    name: str
    start: int
    depth: int
    flags: int

    @property
    def pool_blocks(self) -> int:
        return self.start * self.depth if self.flags & 8 else 0


# what the formatter of ios 7.0.6 writes for this package
ENTRIES = (
    Entry("boot", 0, 1, FLAG_SLICE),
    Entry("plog", 4, 1, FLAG_POOL),
    Entry("nvrm", 2, 3, FLAG_POOL),
    Entry("firm", 2, 1, FLAG_POOL | FLAG_FULL_PAGES),
    Entry("fsys", 1, CE_BLOCKS - 1, FLAG_SLICE | FLAG_FILESYSTEM),
    Entry("scfg", 0, 1, FLAG_LISTED),
    Entry("diag", 0, 1, FLAG_LISTED),
    Entry("fbbt", 0, 1, FLAG_LISTED),
    Entry("\0\0\0\0", 0, 1, FLAG_UNUSED),
)
# spare indices of each pool in the order of its substitutes: the columns of nvrm are chip enables
_SUBSTITUTES = (0, 1, 2, 3, 4, 6, 8, 5, 7, 9, 10, 11)


@dataclass(frozen=True)
class Block:
    bank: int
    block: int


# the blocks vfl lends to the partition table on a flash without bad blocks, from its end downwards
SPARES = tuple(Block(bank, block) for block, banks in (
    (1052, (3, 0, 1)), (1051, (2, 3, 0, 1)), (1050, (2, 3, 0, 1)), (1049, (2, 3, 0, 1)), (1048, (2,)))
    for bank in banks)


def pool_blocks(name: str, entries: tuple[Entry, ...] = ENTRIES) -> tuple[Block, ...]:
    """the blocks behind a pool partition."""
    first = 0
    for entry in entries:
        if entry.name == name and entry.pool_blocks:
            return tuple(SPARES[i] for i in _SUBSTITUTES[first:first + entry.pool_blocks])
        first += entry.pool_blocks
    raise PpnImageError(f"no pool partition {name}")


def _checked(raw: bytearray, at: int) -> bytes:
    struct.pack_into("<H", raw, at, fletcher16(bytes(raw[:at])))
    return bytes(raw)


def build_partition_table(salt: bytes, entries: tuple[Entry, ...] = ENTRIES) -> bytes:
    if len(salt) != SALT_BYTES:
        raise PpnImageError(f"the salt has {SALT_BYTES} bytes")
    if len(entries) > PTAB_SLOTS:
        raise PpnImageError("too many partitions")
    buf = bytearray(BOOT_BYTES)
    struct.pack_into("<4s4I", buf, 0, PTAB_MAGIC, 0, PTAB_MAJOR, PTAB_MINOR, PTAB_GENERATION)
    buf[0x14:0x20] = salt
    places = [(ce, block) for block in range(1, _BOOT_DEPTH + 1) for ce in range(BUSES)][:_BOOT_PLACES]
    struct.pack_into("<2I", buf, _PLACES_AT, _BOOT_DEPTH, _BOOT_PLACES)
    for i, place in enumerate(places):
        struct.pack_into("<2I", buf, _PLACES_AT + 8 + 8 * i, *place)
    struct.pack_into("<9I", buf, _GEOMETRY_AT, 0, 0, 1, BUSES, CE_BLOCKS, PAGES, 32, META_BYTES, 6)

    cemetery = bytearray(_CEMETERY_SUM + 2)
    struct.pack_into("<I", cemetery, 0, _CEMETERY_GATE)
    buf[_CEMETERY_AT:_CEMETERY_AT + len(cemetery)] = _checked(cemetery, _CEMETERY_SUM)
    spares = bytearray(_SPARES_SUM + 2)
    struct.pack_into("<4sH", spares, 0, b"rAps", len(SPARES))
    for i, spare in enumerate(SPARES):
        block = (spare.bank // BUSES) << _CAU_SHIFT | spare.block
        struct.pack_into("<I", spares, _LIST_AT + 4 * i, spare.bank % BUSES << 24 | block)
    buf[_SPARES_AT:_SPARES_AT + len(spares)] = _checked(spares, _SPARES_SUM)
    substitutes = bytearray(_SUBSTITUTES_SUM + 2)
    struct.pack_into("<4sHB", substitutes, 0, b"sbus", len(SPARES), 2)
    substitutes[_LIST_AT:_LIST_AT + len(_SUBSTITUTES)] = bytes(i + _SUBSTITUTE_BASE for i in _SUBSTITUTES)
    buf[_SUBSTITUTES_AT:_SUBSTITUTES_AT + len(substitutes)] = _checked(substitutes, _SUBSTITUTES_SUM)

    padded = entries + (Entry("none", 0, 1, FLAG_UNUSED),) * (PTAB_SLOTS - len(entries))
    for i, entry in enumerate(padded):
        name = entry.name.encode("ascii")
        if len(name) != 4:
            raise PpnImageError(f"a partition name has 4 characters: {entry.name!r}")
        struct.pack_into("<4s3I", buf, _ENTRIES_AT + 16 * i, name[::-1], entry.start, entry.depth, entry.flags)
    return bytes(buf)


@dataclass(frozen=True)
class PartitionTable:
    generation: int
    entries: tuple[Entry, ...]
    spares: tuple[Block, ...]
    substitutes: tuple[int, ...]


def parse_partition_table(raw: bytes) -> PartitionTable:
    if len(raw) < BOOT_BYTES or raw[:4] != PTAB_MAGIC:
        raise PpnImageError("no flash partition table")
    major, minor, generation = struct.unpack_from("<3I", raw, 8)
    if (major, minor) != (PTAB_MAJOR, PTAB_MINOR):
        raise PpnImageError(f"partition table version {major}.{minor}")
    for at, size, magic in ((_CEMETERY_AT, _CEMETERY_SUM, struct.pack("<I", _CEMETERY_GATE)),
                            (_SPARES_AT, _SPARES_SUM, b"rAps"), (_SUBSTITUTES_AT, _SUBSTITUTES_SUM, b"sbus")):
        part = raw[at:at + size]
        if part[:4] != magic or struct.unpack_from("<H", raw, at + size)[0] != fletcher16(part):
            raise PpnImageError(f"bad partition table section at {at:#x}")
    count = struct.unpack_from("<H", raw, _SPARES_AT + 4)[0]
    if count > _SPARE_SLOTS:
        raise PpnImageError(f"{count} spare blocks listed")
    spares = []
    for (value,) in struct.iter_unpack("<I", raw[_SPARES_AT + _LIST_AT:_SPARES_AT + _LIST_AT + 4 * count]):
        cau = value >> _CAU_SHIFT & 1
        spares.append(Block((value >> 24) + BUSES * cau, value & (1 << _CAU_SHIFT) - 1))
    first = _SUBSTITUTES_AT + _LIST_AT
    substitutes = tuple(b - _SUBSTITUTE_BASE for b in raw[first:first + _SUBSTITUTE_SLOTS] if b)
    if any(not 0 <= i < count for i in substitutes):
        raise PpnImageError("a substitute names a spare block that is not listed")
    entries = []
    for name, start, depth, flags in struct.iter_unpack("<4s3I", raw[_ENTRIES_AT:BOOT_BYTES]):
        if not flags & FLAG_UNUSED:
            entries.append(Entry(name[::-1].decode("latin-1"), start, depth, flags))
    return PartitionTable(generation, tuple(entries), tuple(spares), substitutes)


def write_partition_table(img: PpnImage, salt: bytes) -> None:
    """the boot block is block 0 of the first cau on both buses."""
    table = build_partition_table(salt)
    for bank in range(BUSES):
        for page in range(BOOT_COPIES):
            img.write_boot_page(bank, 0, page, table)


# the effaceable driver scans pages 16 to 111 of every plog block, and takes the newest unit it finds
EFFACEABLE_PAGE = 16


def write_effaceable_unit(img: PpnImage, unit: bytes) -> None:
    """stores an effaceable storage unit (effaceable.build_unit) in every block of the plog partition."""
    for place in pool_blocks("plog"):
        img.write_boot_page(place.bank, place.block, EFFACEABLE_PAGE, unit, slc=True)
