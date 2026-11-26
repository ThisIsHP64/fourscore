"""yaftl layout for a freshly written, defect free flash (docs/nand-a4.md section 6).

the builder lays logical pages 0..n-1 sequentially into user blocks, adds one open
index block and a clean context slot in the first control block, so a mount takes
the fast path and never needs a restore scan.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import Protocol

from .nandcrypto import FlashWriter, PageKey
from .nandimg import PAGE_BYTES
from .vsvfl import CONTROL_BLOCKS, PAGES_PER_SUBLK, RESERVED_VIRTUAL_BLOCKS, USABLE_BLOCKS, virtual_to_physical

P = PAGES_PER_SUBLK
# the last page of every block holds its btoc, so data pages per block is one less
USER_PAGES_PER_BLOCK = P - 1
INDEX_ENTRIES = PAGE_BYTES // 4
EMPTY32 = 0xFFFFFFFF

NUM_BLOCKS = USABLE_BLOCKS
NUM_I_BLOCKS = 3
NUM_CACHES = 10
# virtual blocks 0 to 15 lie over the boot area and vfl ring; the vfl remaps them into its spare
# pool (vsvfl.RESERVED_VIRTUAL_BLOCKS), and the builder still leaves them out of every ftl list
FIRST_FTL_BLOCK = RESERVED_VIRTUAL_BLOCKS
CTRL_PAGES = 10
INDEX_BLOCK = 19
FIRST_USER_BLOCK = 20
TOC_ARRAY_LENGTH = (P * NUM_BLOCKS * 4 + PAGE_BYTES - 1) // PAGE_BYTES
TOTAL_PAGES = (NUM_BLOCKS - 8) * USER_PAGES_PER_BLOCK - NUM_I_BLOCKS * P
# the kernel block device exports 99 percent of totalPages (integer division first, fits the
# measured 1913076 pages for this layout) and lwvm compares its header against that exact size
EXPORTED_PAGES = TOTAL_PAGES // 100 * 99

PAGETYPE_INDEX = 0x04
PAGETYPE_CLOSED = 0x08
PAGETYPE_LBN = 0x10
PAGETYPE_FTL_CLEAN = 0x20

ST_ALLOCATED = 0x01
ST_FTLCTRL = 0x02
ST_GC = 0x04
ST_FTLCTRL_SEL = 0x10
ST_I_GC = 0x20
ST_FREE = 0xFF
# the kernel ftl panics on status 0 (iboot only logs it) and would erase blocks marked free, so
# the reserved blocks use the control status, which its block accounting neither counts nor allocates
ST_RESERVED = ST_FTLCTRL


class YaftlError(ValueError):
    """raised when the logical image does not fit the flash."""


class LpnSource(Protocol):
    """a sequence of logical pages, each exactly one flash page of data."""

    def __len__(self) -> int: ...

    def page(self, lpn: int) -> bytes: ...


@dataclass(frozen=True)
class BytesSource:
    """serves a bytes object as logical pages, padding the tail with zeros."""

    data: bytes

    def __len__(self) -> int:
        return (len(self.data) + PAGE_BYTES - 1) // PAGE_BYTES

    def page(self, lpn: int) -> bytes:
        chunk = self.data[lpn * PAGE_BYTES:(lpn + 1) * PAGE_BYTES]
        return chunk.ljust(PAGE_BYTES, b"\x00")


def spare(lpn: int, usn: int, ptype: int) -> bytes:
    """the 12 byte metadata of a page; field_8 and field_a stay zero like the vendor code."""
    return struct.pack("<IIBBH", lpn, usn, 0, ptype, 0)


def user_vpn(lpn: int) -> int:
    return (FIRST_USER_BLOCK + lpn // USER_PAGES_PER_BLOCK) * P + lpn % USER_PAGES_PER_BLOCK


def _u32_page(values: list[int]) -> bytes:
    return struct.pack(f"<{len(values)}I", *values).ljust(PAGE_BYTES, b"\xff")


def _u16_page(values: list[int]) -> bytes:
    return struct.pack(f"<{len(values)}H", *values).ljust(PAGE_BYTES, b"\xff")


def _put(w: FlashWriter, vpn: int, data: bytes, meta: bytes, key: PageKey = PageKey.META,
         tweak: int | None = None) -> None:
    loc = virtual_to_physical(vpn)
    w.write(loc.ce, loc.row, data.ljust(PAGE_BYTES, b"\xff"), meta, key, tweak)


@dataclass(frozen=True)
class Layout:
    """derived block counts for n logical pages."""

    pages: int
    user_blocks: int
    open_pages: int
    index_pages: int
    context_usn: int

    @classmethod
    def for_pages(cls, pages: int) -> Layout:
        if pages < 1:
            raise YaftlError("need at least one logical page")
        user_blocks = (pages + USER_PAGES_PER_BLOCK - 1) // USER_PAGES_PER_BLOCK
        index_pages = (pages + INDEX_ENTRIES - 1) // INDEX_ENTRIES
        # one index block holds 1023 index pages, which covers the whole flash
        if FIRST_USER_BLOCK + user_blocks > NUM_BLOCKS or pages > TOTAL_PAGES:
            raise YaftlError(f"{pages} logical pages exceed the ftl capacity of {TOTAL_PAGES}")
        open_pages = pages - (user_blocks - 1) * USER_PAGES_PER_BLOCK
        return cls(pages, user_blocks, open_pages, index_pages, user_blocks + 2)

    @property
    def last_user_block(self) -> int:
        return FIRST_USER_BLOCK + self.user_blocks - 1


def block_status(lay: Layout) -> list[int]:
    status = [ST_FREE] * NUM_BLOCKS
    for b in range(FIRST_FTL_BLOCK):
        status[b] = ST_RESERVED
    status[CONTROL_BLOCKS[0]] = ST_FTLCTRL_SEL
    for b in CONTROL_BLOCKS[1:]:
        status[b] = ST_FTLCTRL
    status[INDEX_BLOCK] = ST_I_GC
    for b in range(FIRST_USER_BLOCK, lay.last_user_block):
        status[b] = ST_ALLOCATED
    status[lay.last_user_block] = ST_GC
    return status


def build_context_header(lay: Layout) -> bytes:
    status = block_status(lay)
    free = sum(1 for s in status if s == ST_FREE)
    i_available = NUM_I_BLOCKS - 1
    hdr = bytearray(0x96)
    hdr[0:4] = b"CX01"
    struct.pack_into("<II", hdr, 0x04, NUM_I_BLOCKS, TOTAL_PAGES)
    struct.pack_into("<I", hdr, 0x0C, lay.last_user_block)
    struct.pack_into("<I", hdr, 0x10, lay.context_usn)
    struct.pack_into("<I", hdr, 0x14, INDEX_BLOCK)
    struct.pack_into("<I", hdr, 0x18, lay.context_usn)
    struct.pack_into("<IIII", hdr, 0x1C, free - i_available, i_available,
                     lay.user_blocks, 1)
    struct.pack_into("<I", hdr, 0x2C, NUM_CACHES)
    struct.pack_into("<HHHH", hdr, 0x5C, TOC_ARRAY_LENGTH, 1, INDEX_ENTRIES, NUM_CACHES)
    struct.pack_into("<HH", hdr, 0x66, lay.open_pages, lay.index_pages)
    hdr[0x94] = 0x63
    return bytes(hdr)


def write_yaftl(w: FlashWriter, source: LpnSource) -> Layout:
    """writes index, user and control structures for every page of source."""
    lay = Layout.for_pages(len(source))
    usn_of = {FIRST_USER_BLOCK + b: 2 + b for b in range(lay.user_blocks)}

    # index block: one page per 2048 logical pages, usn 1, left open without a btoc
    for t in range(lay.index_pages):
        first = t * INDEX_ENTRIES
        vpns = [user_vpn(i) if i < lay.pages else EMPTY32
                for i in range(first, first + INDEX_ENTRIES)]
        _put(w, INDEX_BLOCK * P + t, _u32_page(vpns), spare(t, 1, PAGETYPE_INDEX))

    # user blocks, each stamped with its own usn, closed ones end in a btoc page
    for b in range(lay.user_blocks):
        block = FIRST_USER_BLOCK + b
        first = b * USER_PAGES_PER_BLOCK
        count = min(USER_PAGES_PER_BLOCK, lay.pages - first)
        for k in range(count):
            lpn = first + k
            _put(w, block * P + k, source.page(lpn), spare(lpn, usn_of[block], PAGETYPE_LBN),
                 PageKey.FILESYSTEM, lpn)
        if block != lay.last_user_block:
            btoc = [first + k for k in range(USER_PAGES_PER_BLOCK)] + [EMPTY32]
            _put(w, block * P + USER_PAGES_PER_BLOCK, _u32_page(btoc),
                 spare(EMPTY32, usn_of[block], PAGETYPE_CLOSED))

    _write_context_slot(w, lay)
    return lay


def _write_context_slot(w: FlashWriter, lay: Layout) -> None:
    """slot 0 of the first control block; the page after the slot is left erased as the clean mark."""
    first_open = (lay.user_blocks - 1) * USER_PAGES_PER_BLOCK
    user_btoc = [first_open + k if k < lay.open_pages else EMPTY32 for k in range(P)]
    index_btoc = [k if k < lay.index_pages else EMPTY32 for k in range(P)]
    toc = [INDEX_BLOCK * P + t if t < lay.index_pages else EMPTY32 for t in range(TOC_ARRAY_LENGTH)]
    status = block_status(lay)
    valid_d = [0] * NUM_BLOCKS
    erase = [0] * NUM_BLOCKS
    for b in range(FIRST_USER_BLOCK, lay.last_user_block + 1):
        valid_d[b] = USER_PAGES_PER_BLOCK if b != lay.last_user_block else lay.open_pages
        erase[b] = 1
    valid_i = [0] * NUM_BLOCKS
    valid_i[INDEX_BLOCK] = lay.index_pages
    erase[INDEX_BLOCK] = 1
    stats = bytearray(PAGE_BYTES)
    struct.pack_into("<I", stats, PAGE_BYTES - 4, 0x00010003)

    pages = [
        build_context_header(lay),
        _u32_page(user_btoc),
        _u32_page(index_btoc),
        bytes(stats),
        _u32_page(toc),
        bytes(status).ljust(PAGE_BYTES, b"\xff"),
        _u16_page([0] * NUM_BLOCKS),
        _u32_page(erase),
        _u16_page(valid_i),
        _u16_page(valid_d),
    ]
    if len(pages) != CTRL_PAGES:
        raise YaftlError("context slot size drifted from the control block offset")
    meta = spare(EMPTY32, lay.context_usn, PAGETYPE_FTL_CLEAN)
    for k, page in enumerate(pages):
        _put(w, CONTROL_BLOCKS[0] * P + k, page, meta)
