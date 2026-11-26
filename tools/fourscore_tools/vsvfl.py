"""vsvfl structures for a defect free flash (docs/nand-a4.md section 5).

virtual pages rotate over 4 ces and 2 block planes, so one virtual block spans
physical blocks 2v and 2v+1 on every ce. this module writes the special pages
and the vfl context that make the vfl layer open, and maps virtual pages to
physical locations for the ftl layer above.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass

from . import syscfg
from .nandcrypto import FlashWriter, PageKey
from .nandimg import BLOCKS_PER_CHIP, PAGE_BYTES, PAGES_PER_BLOCK

NUM_CE = 4
BANKS_PER_CE = 2
BANKS_TOTAL = NUM_CE * BANKS_PER_CE
PAGES_PER_SUBLK = PAGES_PER_BLOCK * BANKS_TOTAL
BLOCKS_PER_BANK_VFL = BLOCKS_PER_CHIP // BANKS_PER_CE

SPECIAL_BLOCK = BLOCKS_PER_CHIP - 1
CTX_RING_BLOCKS = (16, 17, 18, 19)
CTX_COPIES = 8
CTX_BYTES = 0x800
POOL_MAP_ENTRIES = 820
POOL_MAP_EMPTY = 0xFFF0
VENDOR_TYPE = 0x100014
# iboot 1219 queries this vfl field (selector 0x71) and refuses anything but 2 as "legacy ftl"
FTL_TYPE_YAFTL = 2
# the ftl sees this many virtual blocks per bank, and the spare pool starts right after
USABLE_BLOCKS = 1900
CONTROL_BLOCKS = (16, 17, 18)
# ftl virtual blocks 0 to 15 sit on physical blocks 0 to 31 (boot partitions, vfl ring). yaftl's
# restore after an unclean stop erases every virtual block it cannot read as its own, so these
# physical blocks are listed as bad and remapped to spare pool blocks: the ftl then never reaches
# them, while the partition scheme and the ring keep addressing them physically
RESERVED_VIRTUAL_BLOCKS = 16

MAGIC_SIGNATURE = b"NANDDRIVERSIGN\0\0"
MAGIC_BBT = b"DEVICEINFOBBT\0\0\0"
# syscfg lives in a special page of ce 0, the kernel searches for it by name like the other two
MAGIC_SYSCFG = b"DEVICEUNIQUEINFO"
# "110C" selects vsvfl, flags 0x00010006 turn metadata whitening on
SIGNATURE_PAYLOAD = bytes.fromhex("3131304306000100")
SPECIAL_META_MARK = 0xA5
CTX_META_TYPE = 0x80


@dataclass(frozen=True)
class PhysLoc:
    ce: int
    block: int
    page: int

    @property
    def row(self) -> int:
        # one physical bank per chip, so the row is block major with no bank offset
        return self.block * PAGES_PER_BLOCK + self.page


def virtual_to_physical(vpn: int) -> PhysLoc:
    """maps a virtual page number like vsvfl.c:197 plus remap_block for the retired blocks."""
    if vpn < 0:
        raise ValueError("negative virtual page number")
    bank = vpn % BANKS_TOTAL
    ce = bank % NUM_CE
    plane = (bank // NUM_CE) & 1
    vblock = vpn // PAGES_PER_SUBLK
    page = (vpn % PAGES_PER_SUBLK) // BANKS_TOTAL
    if vblock < RESERVED_VIRTUAL_BLOCKS:
        # retired by the context's pool map (reserved_pool_map), slot v of each bank
        vblock += USABLE_BLOCKS
    block = 2 * vblock + plane
    if block >= BLOCKS_PER_CHIP:
        raise ValueError(f"virtual page {vpn} beyond the flash")
    return PhysLoc(ce, block, page)


def special_page(magic: bytes, payload: bytes) -> bytes:
    """a special page: 16 byte magic, length at 0x34, payload at 0x38."""
    if len(magic) != 16:
        raise ValueError("special page magic must be 16 bytes")
    buf = bytearray(PAGE_BYTES)
    buf[0:16] = magic
    struct.pack_into("<I", buf, 0x34, len(payload))
    buf[0x38:0x38 + len(payload)] = payload
    return bytes(buf)


def vfl_checksums(body: bytes) -> tuple[int, int]:
    """the two checksums over the first 0x7f8 context bytes (vsvfl.c:219)."""
    words = struct.unpack("<510I", body[:0x7F8])
    total = sum(words) & 0xFFFFFFFF
    xored = 0
    for w in words:
        xored ^= w
    return (total + 0xAABBCCDD) & 0xFFFFFFFF, xored ^ 0xAABBCCDD


def reserved_pool_map(usable_blocks: int = USABLE_BLOCKS,
                      reserved_virtual: int = RESERVED_VIRTUAL_BLOCKS) -> tuple[list[int], list[int]]:
    """pool map entries and per bank replacement counts that retire physical blocks
    0 .. 2 * reserved_virtual - 1. slots fill in the order vsvfl_replace_bad_block uses
    (vsvfl.c:497): bank b (the physical block's plane) at count + per_bank * b."""
    per_bank = BLOCKS_PER_BANK_VFL - usable_blocks
    if reserved_virtual > per_bank or BANKS_PER_CE * per_bank > POOL_MAP_ENTRIES:
        raise ValueError("spare pool too small for the reserved blocks")
    entries = [POOL_MAP_EMPTY] * POOL_MAP_ENTRIES
    counts = [0] * BANKS_PER_CE
    for pblock in range(2 * reserved_virtual):
        bank = pblock % BANKS_PER_CE
        entries[counts[bank] + per_bank * bank] = pblock
        counts[bank] += 1
    return entries, counts


def build_vfl_context(usn_inc: int = 1, usn_dec: int = 0xFFFFFFFE,
                      control_blocks: tuple[int, ...] = CONTROL_BLOCKS,
                      usable_blocks: int = USABLE_BLOCKS,
                      reserved_virtual: int = RESERVED_VIRTUAL_BLOCKS) -> bytes:
    """a context for a defect free flash: ring at blocks 16 to 19, and the physical blocks
    under ftl virtual blocks 0 .. reserved_virtual - 1 remapped into the spare pool."""
    ctx = bytearray(CTX_BYTES)
    pool_blocks = BANKS_PER_CE * (BLOCKS_PER_BANK_VFL - usable_blocks)
    entries, counts = reserved_pool_map(usable_blocks, reserved_virtual)
    struct.pack_into("<III", ctx, 0x000, usn_inc, usn_dec, FTL_TYPE_YAFTL)
    # next free ring page: eight copies were written, so the next write starts at page 8
    struct.pack_into("<HH", ctx, 0x00C, 0, CTX_COPIES)
    struct.pack_into("<H", ctx, 0x010, CTX_RING_BLOCKS[0])
    struct.pack_into("<H", ctx, 0x014, sum(counts))
    ctx[0x016:0x016 + len(counts)] = bytes(counts)
    struct.pack_into("<H", ctx, 0x01A, pool_blocks)
    struct.pack_into("<H", ctx, 0x01E, pool_blocks)
    struct.pack_into(f"<{POOL_MAP_ENTRIES}H", ctx, 0x026, *entries)
    struct.pack_into("<4H", ctx, 0x68E, *CTX_RING_BLOCKS)
    struct.pack_into("<HH", ctx, 0x696, usable_blocks, usable_blocks)
    padded = tuple(control_blocks) + (0xFFFF,) * (3 - len(control_blocks))
    struct.pack_into("<3H", ctx, 0x69A, *padded)
    struct.pack_into("<I", ctx, 0x6DA, VENDOR_TYPE)
    struct.pack_into("<I", ctx, 0x7F4, 2)
    c1, c2 = vfl_checksums(bytes(ctx))
    struct.pack_into("<II", ctx, 0x7F8, c1, c2)
    return bytes(ctx)


def _special_meta() -> bytes:
    return bytes([SPECIAL_META_MARK]) + b"\xff" * 11


def write_vfl(w: FlashWriter, ctx: bytes | None = None) -> None:
    """writes the special pages and eight identical context copies on every ce."""
    context = build_vfl_context() if ctx is None else ctx
    bbt = special_page(MAGIC_BBT, b"\xff" * ((BLOCKS_PER_CHIP + 7) // 8))
    sig = special_page(MAGIC_SIGNATURE, SIGNATURE_PAYLOAD)
    cfg = special_page(MAGIC_SYSCFG, syscfg.build_syscfg())
    usn_dec = struct.unpack_from("<I", context, 4)[0]
    ctx_meta = struct.pack("<I", usn_dec) + b"\xff" * 4 + bytes([0, CTX_META_TYPE]) + b"\xff\xff"
    ctx_page = context.ljust(PAGE_BYTES, b"\x00")
    for ce in range(NUM_CE):
        base = SPECIAL_BLOCK * PAGES_PER_BLOCK
        if ce == 0:
            w.write(ce, base, sig, _special_meta(), PageKey.META)
            w.write(ce, base + 2, cfg, _special_meta(), PageKey.META)
        w.write(ce, base + 1, bbt, _special_meta(), PageKey.META)
        ring = CTX_RING_BLOCKS[0] * PAGES_PER_BLOCK
        for copy in range(CTX_COPIES):
            w.write(ce, ring + copy, ctx_page, ctx_meta, PageKey.META)
