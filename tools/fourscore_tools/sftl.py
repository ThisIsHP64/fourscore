"""the swiss ftl of ios 7 on the emulated iphone 5 flash: a reader, and a writer for whole images.

a superblock is the same block of every bank, and its 4 KiB logical blocks go to the banks page by page.
each carries 16 metadata bytes with a rising number, the weave. a full superblock ends with a summary of
what it holds, and a context superblock stores the whole map. mounting loads the newest context, then
replays every superblock written after it. docs/iphone5/flash.md describes the formats.
"""

from __future__ import annotations

import struct
from bisect import bisect_right
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from typing import Protocol

from .ppnimg import BANKS, BLOCKS, META_BYTES, PAGE_BYTES, PAGES, SLC_PAGES, SPARES, Block, PpnImage

LBA_BYTES = 4096
LBA_META = 16
PAGE_LBAS = PAGE_BYTES // LBA_BYTES
SB_LBAS = BANKS * PAGES * PAGE_LBAS
SUPERBLOCKS = 1048
# what the driver of ios 7.0.6 exports on this package, plus 16 it keeps for itself
EXPORTED_LBAS = 3_906_250
TOTAL_LBAS = EXPORTED_LBAS + 16
MEDIA_BYTES = EXPORTED_LBAS * LBA_BYTES

UNMAPPED = 0x7FFFFF
TOKEN_PAD = 0xFFFF0000
TOKEN_DELETE = 0xFFFF0001

META_USER, META_INTERNAL, META_SUMMARY, META_CONTEXT, META_VFL, META_SPECIAL = 1, 2, 0x1C, 0x1F, 0x20, 0x30
SB_FREE, SB_CLOSED, SB_OPEN, SB_OPEN_COPY, SB_CONTEXT, SB_NONE = 1, 3, 4, 5, 7, 8

VFL_BLOCKS = (1055, 1054)
VFL_HEADER = 0xFFFF
USE_NORMAL, USE_BOOT, USE_BORROWED, USE_RESERVED, USE_VFL = 0, 0xB002, 0xB003, 0xBFF0, 0xBFF1
USE_SIGNATURE, USE_SPECIAL_4, USE_SPECIAL_5 = 0xC101, 0xC104, 0xC105

# context sections in media order, as (id, logical blocks); the map tree follows them
_BASE, _STATS, _ARRAY, _TREE, _SEQUENCES, _READS = 1, 2, 3, 4, 5, 6
_SECTIONS = ((_BASE, 4), (_STATS, 4), (_ARRAY, 4), (_SEQUENCES, 8), (_READS, 4))
_ARRAY_AT = 8
_TREE_AT = sum(n for _, n in _SECTIONS)
_ENTRY_BYTES = {_ARRAY: 8, _SEQUENCES: 16, _READS: 4}
_TREE_ROUND = 16
_TREE_RUNS = 511
_TREE_NODE = 0xFFFFFFF0
_TREE_END = 0xFFFFFFFF
# the kernel's own trees never hold a longer unmapped run
_TREE_GAP = 0x8000

_SUMMARY = struct.Struct("<4I")
_SUMMARY_ENTRIES = PAGE_BYTES // _SUMMARY.size - 1
DATA_LBAS = SB_LBAS - PAGE_LBAS


class SftlError(ValueError):
    """raised for media that does not follow the format, or data that does not fit it."""


@dataclass(frozen=True)
class Meta:
    kind: int
    flag: int
    weave: int
    lba: int
    user: int

    @classmethod
    def parse(cls, raw: bytes) -> Meta:
        lba, user = struct.unpack_from("<2I", raw, 8)
        return cls(raw[0], raw[1], int.from_bytes(raw[2:8], "little"), lba, user)

    def pack(self) -> bytes:
        return bytes((self.kind, self.flag)) + self.weave.to_bytes(6, "little") + struct.pack(
            "<2I", self.lba, self.user)


@dataclass(frozen=True)
class Run:
    """logical blocks lba to lba + count - 1 at consecutive places from vba on."""

    lba: int
    vba: int
    count: int


class RunMap:
    """the map from logical to virtual blocks, kept as sorted runs that do not overlap."""

    def __init__(self) -> None:
        self._starts: list[int] = []
        self._runs: list[Run] = []

    def runs(self) -> Sequence[Run]:
        return self._runs

    def lookup(self, lba: int) -> int | None:
        i = bisect_right(self._starts, lba) - 1
        if i < 0 or lba >= self._runs[i].lba + self._runs[i].count:
            return None
        return self._runs[i].vba + lba - self._runs[i].lba

    def _replace(self, lba: int, count: int, new: list[Run]) -> None:
        end = lba + count
        lo = bisect_right(self._starts, lba) - 1
        if lo < 0 or self._runs[lo].lba + self._runs[lo].count <= lba:
            lo += 1
        hi = lo
        kept: list[Run] = []
        while hi < len(self._runs) and self._runs[hi].lba < end:
            old = self._runs[hi]
            if old.lba < lba:
                kept.append(Run(old.lba, old.vba, lba - old.lba))
            if old.lba + old.count > end:
                new = [*new, Run(end, old.vba + end - old.lba, old.lba + old.count - end)]
            hi += 1
        runs = kept + new
        self._runs[lo:hi] = runs
        self._starts[lo:hi] = [r.lba for r in runs]

    def map(self, run: Run) -> None:
        if run.count:
            self._replace(run.lba, run.count, [run])

    def unmap(self, lba: int, count: int) -> None:
        if count:
            self._replace(lba, count, [])


@dataclass
class Volume:
    """a mounted flash image, read only."""

    img: PpnImage
    usage: list[tuple[int, ...]] = field(default_factory=list)
    superblocks: int = 0
    exported: int = 0
    context_sb: int = -1
    context_weave: int = -1
    open_sbs: set[int] = field(default_factory=set)
    next_weave: int = 0
    replayed: list[int] = field(default_factory=list)
    map: RunMap = field(default_factory=RunMap)

    @classmethod
    def mount(cls, img: PpnImage) -> Volume:
        vol = cls(img)
        vol._load_vfl()
        firsts = {}
        for sb in range(vol.superblocks):
            if vol.banks(sb):
                meta = vol._meta(sb, 0)
                if meta is not None:
                    firsts[sb] = meta
        vol._load_context(firsts)
        vol._replay(firsts)
        return vol

    def _load_vfl(self) -> None:
        for bank in range(BANKS):
            log: dict[int, tuple[int, bytes]] = {}
            for block in VFL_BLOCKS:
                for number in range(SLC_PAGES):
                    page = self.img.read_page(bank, block, number)
                    if page is None:
                        break
                    if not page.slc or page.meta[0] != META_VFL:
                        raise SftlError(f"page {number} of vfl block {block} is no vfl page")
                    section, position = struct.unpack_from("<xHxI", page.meta)
                    log[~position & 0xFFFFFFFF] = section, page.data
            headers = [p for p, (section, _) in log.items() if section == VFL_HEADER]
            if not headers:
                continue
            header = log[max(headers)][1]
            _, self.exported, _, count = struct.unpack_from("<3IH", header)
            if not 0 < count <= BLOCKS:
                raise SftlError(f"{count} superblocks in the vfl header")
            usage = []
            for table in range(BANKS):
                position = struct.unpack_from("<I", header, 0x200 + 32 * table)[0]
                if log.get(position, (None, b""))[0] != table:
                    raise SftlError(f"the vfl header points to page {position} for table {table}")
                usage.append(struct.unpack_from(f"<{BLOCKS}H", log[position][1]))
            self.usage, self.superblocks = usage, count
            return
        raise SftlError("no vfl header on any bank")

    def banks(self, sb: int) -> tuple[int, ...]:
        """the banks whose block belongs to a superblock; the others are bad, reserved, or lent out."""
        return tuple(b for b in range(BANKS) if self.usage[b][sb] == USE_NORMAL)

    def capacity(self, sb: int) -> int:
        return len(self.banks(sb)) * PAGES * PAGE_LBAS

    def _place(self, sb: int, offset: int) -> tuple[int, int, int]:
        banks = self.banks(sb)
        page, slot = divmod(offset, PAGE_LBAS)
        if not banks or offset >= self.capacity(sb):
            raise SftlError(f"superblock {sb} has no block {offset}")
        return banks[page % len(banks)], page // len(banks), slot

    def _slot(self, sb: int, offset: int) -> tuple[Meta, bytes] | None:
        bank, number, slot = self._place(sb, offset)
        page = self.img.read_page(bank, sb, number)
        if page is None:
            return None
        return (Meta.parse(page.meta[LBA_META * slot:LBA_META * (slot + 1)]),
                page.data[LBA_BYTES * slot:LBA_BYTES * (slot + 1)])

    def _meta(self, sb: int, offset: int) -> Meta | None:
        found = self._slot(sb, offset)
        return found[0] if found else None

    def _need(self, sb: int, offset: int) -> tuple[Meta, bytes]:
        found = self._slot(sb, offset)
        if found is None:
            raise SftlError(f"block {offset} of superblock {sb} is erased")
        return found

    def _load_context(self, firsts: dict[int, Meta]) -> None:
        found = [(m.weave, sb) for sb, m in firsts.items() if m.kind == META_CONTEXT and m.flag == _BASE]
        if not found:
            raise SftlError("no ftl context")
        weave, sb = max(found)
        lba, offset = 0, _TREE_AT
        while lba < TOTAL_LBAS:
            meta, node = self._need(sb, offset)
            if (meta.kind, meta.flag, meta.weave) != (META_CONTEXT, _TREE, weave + offset):
                raise SftlError(f"block {offset} of the context is no part of its map")
            words = struct.unpack(f"<{LBA_BYTES // 4}I", node)
            if words[:2] != (lba, _TREE_NODE):
                raise SftlError(f"the map tree goes on at {words[0]:#x} instead of {lba:#x}")
            for i in range(2, len(words), 2):
                vba, count = words[i], words[i + 1]
                if vba == _TREE_END:
                    break
                if vba != UNMAPPED:
                    self.map.map(Run(lba, vba, count))
                lba += count
            offset += 1
        self.context_sb, self.context_weave, self.next_weave = sb, weave, weave + offset
        array = b"".join(self._need(sb, _ARRAY_AT + i)[1] for i in range(4))
        self.open_sbs = {i for i in range(self.superblocks) if array[8 * i] in (SB_OPEN, SB_OPEN_COPY)}

    def summary(self, sb: int) -> tuple[Meta, list[tuple[int, int, int, int]]] | None:
        """entries (weave offset, user sequence, lba, count) of a closed superblock."""
        capacity = self.capacity(sb)
        meta = self._meta(sb, capacity - 1)
        if meta is None or meta.kind != META_SUMMARY:
            return None
        length = meta.user & 0xFFFF
        if length not in (4, 8):
            raise SftlError(f"superblock {sb} has a summary of {length} blocks")
        raw = b"".join(self._need(sb, capacity - length + i)[1] for i in range(length))
        entries = []
        for entry in _SUMMARY.iter_unpack(raw):
            if not entry[3]:
                break
            entries.append(entry)
        if sum(e[3] for e in entries) > capacity - length:
            raise SftlError(f"the summary of superblock {sb} lists more than it can hold")
        return meta, entries

    def _writes(self, sb: int, first: Meta, by_block: bool) -> Iterator[tuple[int, int, int, int]]:
        """what a superblock holds as (weave, lba, vba, count), in media order."""
        found = None if by_block else self.summary(sb)
        base = sb * SB_LBAS
        if found is not None:
            offset = 0
            for weave, _, lba, count in found[1]:
                yield first.weave + weave, lba, base + offset, count
                offset += count
            return
        for offset in range(self.capacity(sb)):
            meta = self._meta(sb, offset)
            if meta is None or meta.kind == META_SUMMARY:
                return
            if meta.kind not in (META_USER, META_INTERNAL):
                raise SftlError(f"block {offset} of superblock {sb} has metadata type {meta.kind:#x}")
            yield meta.weave, meta.lba, base + offset, 1

    def _replay(self, firsts: dict[int, Meta]) -> None:
        # copies made while cleaning up keep a newer weave than what they replace, so weave order decides
        writes: list[tuple[int, int, int, int]] = []
        for sb, first in firsts.items():
            if first.kind == META_CONTEXT:
                continue
            if first.weave > self.context_weave:
                writes += self._writes(sb, first, False)
            elif sb in self.open_sbs:
                # the context has its first part, and a run of its summary could cross the two
                writes += [w for w in self._writes(sb, first, True) if w[0] > self.context_weave]
            else:
                continue
            self.replayed.append(sb)
        for weave, lba, vba, count in sorted(writes):
            self.next_weave = max(self.next_weave, weave + count)
            if lba == TOKEN_PAD:
                continue
            if lba == TOKEN_DELETE:
                payload = self._need(*divmod(vba, SB_LBAS))[1]
                pairs = struct.unpack_from("<I", payload)[0]
                if pairs > (LBA_BYTES - 4) // 8:
                    raise SftlError(f"a trim lists {pairs} runs")
                for start, length in struct.iter_unpack("<2I", payload[4:4 + 8 * pairs]):
                    self.map.unmap(start, length)
                continue
            if lba + count > TOTAL_LBAS:
                raise SftlError(f"logical block {lba:#x} is past the end")
            self.map.map(Run(lba, vba, count))

    def read(self, lba: int) -> bytes:
        """one logical block; a block never written reads as zeros."""
        if not 0 <= lba < EXPORTED_LBAS:
            raise SftlError(f"logical block {lba} is outside the volume")
        vba = self.map.lookup(lba)
        if vba is None:
            return bytes(LBA_BYTES)
        meta, data = self._need(*divmod(vba, SB_LBAS))
        if meta.lba != lba:
            raise SftlError(f"the map finds logical block {meta.lba} in place of {lba}")
        return data


class BlockSource(Protocol):
    """content for the volume: sorted runs of logical blocks, everything else stays unmapped."""

    def extents(self) -> Sequence[tuple[int, int]]: ...

    def read(self, lba: int, count: int) -> bytes: ...


def _usage_tables() -> list[list[int]]:
    tables = [[USE_NORMAL] * BLOCKS for _ in range(BANKS)]
    for bank, table in enumerate(tables):
        # block 0 of the first two banks is the boot block, which costs its whole superblock
        table[0] = USE_BOOT if bank < 2 else USE_RESERVED
        for block in range(SUPERBLOCKS, VFL_BLOCKS[1]):
            table[block] = USE_RESERVED
        for block in VFL_BLOCKS:
            table[block] = USE_VFL
        # vfl holds back 7 more blocks, one short of a whole row
        if bank != BANKS - 1:
            table[SUPERBLOCKS - 1] = USE_RESERVED
    for spare in SPARES:
        tables[spare.bank][spare.block] = USE_BORROWED
    for use, _, places in _specials():
        for place in places:
            tables[place.bank][place.block] = use
    return tables


def _specials() -> tuple[tuple[int, bytes, tuple[Block, ...]], ...]:
    # the signature carries the version of the format and its geometry; the other two hold no content yet
    signature = bytearray(0x600)
    struct.pack_into("<14I", signature, 0, 0x776D7278, 0, 6, 1, 1, 0, 2, 2, 0x20000, 0, 1, 0, 16, 2)
    struct.pack_into("<I", signature, 0xB8, 3)
    empty = b"\xff" * 0x2000
    return ((USE_SIGNATURE, bytes(signature), (Block(2, 1053),)),
            (USE_SPECIAL_5, empty, (Block(3, 1053), Block(0, 1053))),
            (USE_SPECIAL_4, empty, (Block(2, 1052), Block(1, 1053))))


def write_vfl(img: PpnImage) -> None:
    """the special blocks, and one generation of the block usage log on every bank."""
    for use, payload, places in _specials():
        head = b"".join(struct.pack("<2H", p.bank, p.block) for p in places).ljust(32, b"\xff")
        data = (head + struct.pack("<2I", 1, len(payload))).ljust(0x80, b"\0") + payload
        meta = struct.pack("<BBH12x", META_SPECIAL, 0, use) * PAGE_LBAS
        for place in places:
            for page in range(SLC_PAGES):
                img.write_page(place.bank, place.block, page, data.ljust(PAGE_BYTES, b"\0"), meta, slc=True)

    header = bytearray(PAGE_BYTES)
    struct.pack_into("<3I2H", header, 0, *(0xFFFFFFFF,) * 3, SUPERBLOCKS, SUPERBLOCKS)
    copies = [(block, bank) for block in VFL_BLOCKS for bank in range(BANKS)]
    for i, (block, bank) in enumerate(copies):
        struct.pack_into("<2H", header, 0x100 + 4 * i, block, bank)
    # the kernel only searches a block whose first page is a header, so an empty one starts the log
    log = [(VFL_HEADER, bytes(header))]
    struct.pack_into("<2I", header, 4, EXPORTED_LBAS, 0x100000)
    for number, table in enumerate(_usage_tables()):
        struct.pack_into("<I", header, 0x200 + 32 * number, len(log))
        log.append((number, struct.pack(f"<{BLOCKS}H", *table).ljust(PAGE_BYTES, b"\0")))
    log.append((VFL_HEADER, bytes(header)))
    for position, (section, data) in enumerate(log):
        meta = struct.pack("<BHxI8x", META_VFL, section, ~position & 0xFFFFFFFF).ljust(META_BYTES, b"\xff")
        for bank in range(BANKS):
            img.write_page(bank, VFL_BLOCKS[0], position, data, meta, slc=True)


def _filled(extents: Sequence[tuple[int, int]]) -> list[tuple[int, int]]:
    """joins runs over small gaps and grows one, so that the blocks fill whole superblocks.

    a written superblock then never needs padding, and its summary always fits one page.
    """
    joined: list[tuple[int, int]] = []
    for lba, count in extents:
        if count <= 0 or lba + count > EXPORTED_LBAS or (joined and lba < sum(joined[-1])):
            raise SftlError(f"bad run of {count} blocks at {lba}")
        if joined and lba - sum(joined[-1]) < PAGE_LBAS * 2:
            joined[-1] = joined[-1][0], lba + count - joined[-1][0]
        else:
            joined.append((lba, count))
    missing = -sum(count for _, count in joined) % DATA_LBAS
    if missing:
        ends = [lba for lba, _ in joined[1:]] + [EXPORTED_LBAS]
        gap, at = max((end - sum(run), i) for i, (run, end) in enumerate(zip(joined, ends, strict=True)))
        if gap < missing:
            raise SftlError("no free run is left to complete the last superblock")
        joined[at] = joined[at][0], joined[at][1] + missing
    return joined


def _statistics() -> bytes:
    """counters as (id, length, words); a new volume has them all at zero apart from its size."""
    out = [45]
    for ident in range(1, 0x2C):
        out += [ident, 2, 0, 0]
    out += [0xFF, 22, *(4, 0, 0, 0, SUPERBLOCKS, 0), *(0,) * 10, *(1, 0, SUPERBLOCKS, 0), *(0,) * 2]
    out += [0xFE, 116, *(9, 0, 0, 0, 4185, 0), *(0,) * 110]
    return struct.pack(f"<{len(out)}I", *out).ljust(PAGE_BYTES - 4, b"\0") + struct.pack("<I", SUPERBLOCKS)


def _tree(mapped: Sequence[Run]) -> list[bytes]:
    runs: list[tuple[int, int]] = []
    lba = 0
    for run in [*mapped, Run(TOTAL_LBAS, 0, 0)]:
        while lba < run.lba:
            gap = min(run.lba - lba, _TREE_GAP)
            runs.append((UNMAPPED, gap))
            lba += gap
        if run.count:
            runs.append((run.vba, run.count))
            lba += run.count
    nodes, lba = [], 0
    for first in range(0, len(runs), _TREE_RUNS):
        part = runs[first:first + _TREE_RUNS]
        node = struct.pack("<2I", lba, _TREE_NODE) + b"".join(struct.pack("<2I", *r) for r in part)
        nodes.append(node.ljust(LBA_BYTES, b"\xff"))
        lba += sum(count for _, count in part)
    return nodes + [b"\xff" * LBA_BYTES] * (-len(nodes) % _TREE_ROUND)


def _write_run(img: PpnImage, sb: int, offset: int, blocks: bytes, metas: Sequence[bytes]) -> None:
    for i in range(0, len(metas), PAGE_LBAS):
        page = (offset + i) // PAGE_LBAS
        img.write_page(page % BANKS, sb, page // BANKS, blocks[i * LBA_BYTES:i * LBA_BYTES + PAGE_BYTES],
                       b"".join(metas[i:i + PAGE_LBAS]))


def write_ftl(img: PpnImage, source: BlockSource) -> int:
    """stores the content in superblocks from 2 on, then the context in superblock 1. returns how many."""
    extents = _filled(source.extents())
    total = sum(count for _, count in extents)
    used = total // DATA_LBAS
    if used > SUPERBLOCKS - 64:
        raise SftlError(f"{total} blocks leave the ftl no room to work")
    weave = SB_LBAS + 1
    array = [(SB_NONE, 0, 0), (SB_CONTEXT, 0, 0)]
    sequences = [(0, 0, 0, 0)] * 2
    mapped: list[Run] = []
    pending = iter(extents)
    lba, left = 0, 0
    for sb in range(2, 2 + used):
        user = weave >> 16
        blocks = bytearray()
        metas: list[bytes] = []
        entries: list[bytes] = []
        while len(metas) < DATA_LBAS:
            if not left:
                lba, left = next(pending)
            count = min(left, DATA_LBAS - len(metas))
            data = source.read(lba, count)
            if len(data) != count * LBA_BYTES:
                raise SftlError(f"the source returned {len(data)} bytes for {count} blocks")
            entries.append(_SUMMARY.pack(len(metas), user, lba, count))
            mapped.append(Run(lba, sb * SB_LBAS + len(metas), count))
            metas += [Meta(META_USER, 0, weave + len(metas) + i, lba + i, user).pack() for i in range(count)]
            blocks += data
            lba, left = lba + count, left - count
        if len(entries) > _SUMMARY_ENTRIES:
            raise SftlError(f"superblock {sb} holds {len(entries)} runs")
        _write_run(img, sb, 0, bytes(blocks), metas)
        closing = Meta(META_SUMMARY, PAGE_LBAS << 1, weave, DATA_LBAS, 0xFFFF0000 | PAGE_LBAS).pack()
        _write_run(img, sb, DATA_LBAS, b"".join(entries).ljust(PAGE_BYTES, b"\0"), [closing] * PAGE_LBAS)
        array.append((SB_CLOSED, PAGE_LBAS << 1, DATA_LBAS))
        sequences.append((user, user, user, len(entries)))
        weave += DATA_LBAS
    array += [(SB_FREE, 0, 0)] * (SUPERBLOCKS - len(array))
    sequences += [(0, 0, 0, 0)] * (SUPERBLOCKS - len(sequences))
    _write_context(img, 1, weave, array, sequences, sorted(mapped, key=lambda run: run.lba))
    return used


def _write_context(img: PpnImage, sb: int, weave: int, array: Sequence[tuple[int, int, int]],
                   sequences: Sequence[tuple[int, int, int, int]], mapped: Sequence[Run]) -> None:
    base = bytearray(PAGE_BYTES)
    struct.pack_into("<2I", base, 0, 1, sb)
    struct.pack_into("<I", base, PAGE_BYTES - 4, SUPERBLOCKS)
    content = {
        _BASE: bytes(base),
        _STATS: _statistics(),
        _ARRAY: b"".join(struct.pack("<BB3H", kind, flags, valid, 0, 0) for kind, flags, valid in array),
        _SEQUENCES: b"".join(struct.pack("<4I", *s) for s in sequences),
        _READS: bytes(4 * SUPERBLOCKS),
    }
    tree = _tree(mapped)
    blocks = b"".join(content[section].ljust(n * LBA_BYTES, b"\0") for section, n in _SECTIONS) + b"".join(tree)
    metas: list[bytes] = []
    for section, n in (*_SECTIONS, (_TREE, len(tree))):
        per_block = LBA_BYTES // _ENTRY_BYTES[section] if section in _ENTRY_BYTES else 0
        for i in range(n):
            first = i * per_block
            here = min(per_block, max(0, SUPERBLOCKS - first))
            metas.append(Meta(META_CONTEXT, section, weave + len(metas), here << 16 | first, 0xFFFFFFFF).pack())
    _write_run(img, sb, 0, blocks, metas)
