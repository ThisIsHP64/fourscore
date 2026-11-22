"""raw nand image writer for the emulated iphone 4 flash.

the layout must match qemu/include/hw/arm/s5l8930/fmi.h exactly: one 8208 byte
record per physical page (flag, 8192 data bytes, 12 metadata bytes of which 10
are stored, 3 pad bytes), records grouped per physical chip with a fixed stride.
untouched records are sparse holes, which the emulator reports as erased pages.
"""

from __future__ import annotations

import os
import struct
from dataclasses import dataclass, field
from pathlib import Path

PAGE_BYTES = 8192
META_BYTES = 10
META_LOGICAL_BYTES = 12
RECORD_BYTES = 8208
RECORD_FLAG = 0
RECORD_DATA = 1
RECORD_META = 1 + PAGE_BYTES
FLAG_PROGRAMMED = 0x01

BLOCKS_PER_CHIP = 4152
PAGES_PER_BLOCK = 128
PAGES_PER_CHIP = BLOCKS_PER_CHIP * PAGES_PER_BLOCK
MAX_CHIPS_PER_BUS = 4
BUSES = 2

BOOT_PAGE_BYTES = 0x600


class NandImageError(ValueError):
    """raised for out of range addresses or oversized page payloads."""


@dataclass(frozen=True)
class PhysChip:
    bus: int
    pin: int

    @property
    def index(self) -> int:
        # the emulator numbers chips bus major with a fixed number of pins per bus
        return self.bus * MAX_CHIPS_PER_BUS + self.pin


def virtual_ces(chips_per_bus: int = 2) -> list[PhysChip]:
    """the boot chain's virtual ce order: it alternates buses, pin by pin."""
    return [PhysChip(bus, pin) for pin in range(chips_per_bus) for bus in range(BUSES)]


def image_size() -> int:
    return BUSES * MAX_CHIPS_PER_BUS * PAGES_PER_CHIP * RECORD_BYTES


@dataclass
class NandImage:
    path: Path
    _fd: int = field(init=False, default=-1)

    def __enter__(self) -> NandImage:
        self._fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o644)
        # a sparse file of the full size, so every page not written reads as erased
        os.ftruncate(self._fd, image_size())
        return self

    def __exit__(self, *exc: object) -> None:
        if self._fd >= 0:
            os.close(self._fd)
            self._fd = -1

    def _offset(self, chip: PhysChip, row: int) -> int:
        if not 0 <= row < PAGES_PER_CHIP:
            raise NandImageError(f"row {row} out of range")
        if not (0 <= chip.bus < BUSES and 0 <= chip.pin < MAX_CHIPS_PER_BUS):
            raise NandImageError(f"bad chip {chip}")
        return (chip.index * PAGES_PER_CHIP + row) * RECORD_BYTES

    def write_page(self, chip: PhysChip, row: int, data: bytes, meta: bytes = b"") -> None:
        if len(data) > PAGE_BYTES or len(meta) > META_LOGICAL_BYTES:
            raise NandImageError("page payload too large")
        rec = bytearray(RECORD_BYTES)
        rec[RECORD_FLAG] = FLAG_PROGRAMMED
        rec[RECORD_DATA:RECORD_DATA + PAGE_BYTES] = data.ljust(PAGE_BYTES, b"\xff")
        rec[RECORD_META:RECORD_META + META_LOGICAL_BYTES] = meta.ljust(META_LOGICAL_BYTES, b"\xff")
        os.pwrite(self._fd, bytes(rec), self._offset(chip, row))

    def write_boot_page(self, chip: PhysChip, row: int, data: bytes) -> None:
        """boot pages carry 0x600 raw bytes in the first part of the page, no aes, no whitening."""
        if len(data) > BOOT_PAGE_BYTES:
            raise NandImageError("boot page payload exceeds 0x600 bytes")
        self.write_page(chip, row, data.ljust(BOOT_PAGE_BYTES, b"\xff"))

    def read_page(self, chip: PhysChip, row: int) -> tuple[bool, bytes, bytes]:
        rec = os.pread(self._fd, RECORD_BYTES, self._offset(chip, row))
        programmed = rec[RECORD_FLAG] == FLAG_PROGRAMMED
        return programmed, rec[RECORD_DATA:RECORD_DATA + PAGE_BYTES], rec[RECORD_META:RECORD_META + META_BYTES]


def fletcher16(data: bytes) -> int:
    """the variant used by IOFlashPartitionScheme: seeds of 0xff and folds every 20 bytes."""
    sum1 = sum2 = 0xFF
    i = 0
    remaining = len(data)
    while remaining:
        run = min(remaining, 20)
        remaining -= run
        for _ in range(run):
            sum1 += data[i]
            sum2 += sum1
            i += 1
        sum1 = (sum1 & 0xFF) + (sum1 >> 8)
        sum2 = (sum2 & 0xFF) + (sum2 >> 8)
    sum1 = (sum1 & 0xFF) + (sum1 >> 8)
    sum2 = (sum2 & 0xFF) + (sum2 >> 8)
    return ((sum2 << 8) | sum1) & 0xFFFF


@dataclass(frozen=True)
class Partition:
    name: str
    start_block: int
    num_blocks: int
    flags: int = 0


PART_FULL_PAGES = 0x200
PTAB_MINOR_IOS5 = 6
PTAB_SLOTS = 32


def build_partition_table(parts: list[Partition], generation: int = 1) -> bytes:
    """an ndrG table for a defect free flash: empty bad block lists, no spares or substitutions."""
    if len(parts) > PTAB_SLOTS:
        raise NandImageError("too many partitions")
    buf = bytearray(BOOT_PAGE_BYTES)
    buf[0:4] = b"ndrG"
    struct.pack_into("<III", buf, 8, 0, PTAB_MINOR_IOS5, generation)
    cemetery = bytearray(44)
    struct.pack_into("<I", cemetery, 0, 0xDEADCAFE)
    struct.pack_into("<H", cemetery, 42, fletcher16(bytes(cemetery[:42])))
    buf[0x224:0x224 + 44] = cemetery
    spares = bytearray(0x10C)
    spares[0:4] = b"rAps"
    struct.pack_into("<H", spares, 0x10A, fletcher16(bytes(spares[:0x10A])))
    buf[0x250:0x250 + 0x10C] = spares
    subs = bytearray(0x4C)
    subs[0:4] = b"sbus"
    struct.pack_into("<H", subs, 0x4A, fletcher16(bytes(subs[:0x4A])))
    buf[0x35C:0x35C + 0x4C] = subs
    for slot in range(PTAB_SLOTS):
        off = 0x400 + 16 * slot
        if slot < len(parts):
            p = parts[slot]
            name = p.name.encode("ascii")
            if len(name) != 4:
                raise NandImageError(f"partition name must be 4 characters: {p.name}")
            buf[off:off + 4] = name[::-1]
            struct.pack_into("<III", buf, off + 4, p.start_block, p.num_blocks, p.flags)
        else:
            buf[off:off + 4] = b"none"[::-1]
    return bytes(buf)


# the boot area stays inside the first 16 blocks, which the vfl keeps for itself
# iboot routes reads of a full-pages partition through a path that passes a null
# meta pointer yet still copies 12 meta bytes to it, which overwrites the reset
# vector at va 0. so no default partition carries PART_FULL_PAGES.
# the kernel's IOFlashPartitionScheme blocks in waitForFBBTService until AppleNANDFactoryBBT starts,
# and that driver only matches the nub of an fbbt partition, so the table must list one or no other
# partition nub (plog, fsys) is ever published.
DEFAULT_PARTITIONS = [
    Partition("boot", 0, 1),
    Partition("plog", 1, 1),
    Partition("nvrm", 2, 2),
    Partition("firm", 4, 8),
    Partition("fbbt", 12, 1),
]


def write_boot_area(img: NandImage, parts: list[Partition] = DEFAULT_PARTITIONS,
                    chips_per_bus: int = 2) -> None:
    """writes the partition table and its copy to pages 0 and 1 of every ce."""
    table = build_partition_table(parts)
    for chip in virtual_ces(chips_per_bus):
        img.write_boot_page(chip, 0, table)
        img.write_boot_page(chip, 1, table)


# openiboot (a4 h2fmi_get_encryption_keys) reads the effaceable unit from page 16 of the first
# plog block of every ce, the reference python tools scan every page of the plog blocks
EFFACEABLE_PAGE = 16


def write_effaceable_unit(img: NandImage, unit: bytes, parts: list[Partition] = DEFAULT_PARTITIONS,
                          chips_per_bus: int = 2) -> None:
    """stores an effaceable storage unit (effaceable.build_unit) in the plog partition of every ce."""
    plog = next((p for p in parts if p.name == "plog"), None)
    if plog is None:
        raise NandImageError("no plog partition to hold the effaceable unit")
    row = plog.start_block * PAGES_PER_BLOCK + EFFACEABLE_PAGE
    for chip in virtual_ces(chips_per_bus):
        img.write_boot_page(chip, row, unit)
