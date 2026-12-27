"""reader for the gpu packet capture the emulator writes with -global s5l8930-sgx535.dump=<file> (iphone 4) or
-global s5l8950-sgx543.dump=<file> (iphone 5, whose captures also hold the core's registers).

the layout is documented in qemu/hw/arm/s5l8930/sgx-dump.c. a record is one job packet the hle
microkernel drained plus the memory its words point at (blocks), followed through the sgx mmu to a
fixed depth, so device addresses inside a packet can be resolved offline. page records carry the usse
code pages behind the code base registers, written once and again only when they change, so each
record sees the code as it was when its packet ran. a full record (dump-full) snapshots every mapped
page right before one render packet, and belongs to that record only.
"""

from __future__ import annotations

import struct
from collections import defaultdict
from dataclasses import dataclass, field

FILE_MAGIC = b"SGXDUMP1"
RECORD_MAGIC = 0x50584753
MAP_MAGIC = 0x4D584753
PAGE_MAGIC = 0x47584753
BASE_MAGIC = 0x42584753
FULL_MAGIC = 0x46584753
REGS_MAGIC = 0x52584753
USE_CODE_BASES = 16
PAGE = 0x1000
KIND_RENDER = 1
KIND_TRANSFER = 2
KIND_NAMES = {KIND_RENDER: "render", KIND_TRANSFER: "transfer"}

# packet words whose meaning comes from the kext builders (docs/sgx535.md, "Command buffer rings")
KNOWN_FIELDS: dict[int, dict[int, str]] = {
    KIND_RENDER: {
        0x00: "size",
        0x04: "flags (0x70, |1 first item, |2 last item)",
        0x14: "0x8000000",
        0x1c: "submit stamp << 14 | bits",
        0x20: "submit stamp",
        0x24: "+0x374 block",
        0x90: "stamp record count",
        0x94: "record 0 value",
        0x98: "record 0 address",
        0x9c: "record 1 value",
        0xa0: "record 1 address",
        **{off: f"isp/ta register {i}" for i, off in enumerate(range(0x244, 0x268, 4))},
    },
    KIND_TRANSFER: {
        0x68: "size",
        0x6c: "user command +0x4",
        0x70: "stamp record count",
        0x74: "record 0 value",
        0x78: "record 0 address",
        0x7c: "record 1 value",
        0x80: "record 1 address",
        0x14c: "user command +0x8",
        0x150: "0x1800000",
    },
}


class DumpError(ValueError):
    """raised when a capture file is not a well formed sgx dump."""


@dataclass(frozen=True)
class Block:
    dva: int
    depth: int
    pa: int
    data: bytes

    def word(self, off: int) -> int | None:
        if off < 0 or off + 4 > len(self.data):
            return None
        return int(struct.unpack_from("<I", self.data, off)[0])


@dataclass(frozen=True)
class Mapping:
    """the sgx mmu at one point of the capture: device page -> physical page."""
    kick: int
    pages: dict[int, int]

    def translate(self, dva: int) -> int | None:
        page = self.pages.get(dva & ~(PAGE - 1))
        return None if page is None else page | (dva & (PAGE - 1))


EMPTY_MAPPING = Mapping(0, {})


@dataclass(frozen=True)
class CodePages:
    """usse code pages as of one record: device page -> (physical page, 4 kb of content)."""
    pages: dict[int, tuple[int, bytes]]

    def read(self, dva: int, n: int) -> bytes | None:
        out = bytearray()
        while len(out) < n:
            page = self.pages.get((dva + len(out)) & ~(PAGE - 1))
            if page is None:
                return None
            start = (dva + len(out)) & (PAGE - 1)
            out += page[1][start:start + n - len(out)]
        return bytes(out)


EMPTY_CODE = CodePages({})
EMPTY_FULL = CodePages({})


@dataclass(frozen=True)
class Record:
    kind: int
    kick: int
    packet: int
    blocks: tuple[Block, ...]
    index: int = 0
    mapping: Mapping = EMPTY_MAPPING
    code: CodePages = EMPTY_CODE
    code_bases: tuple[int, ...] = (0,) * USE_CODE_BASES
    # every mapped page as of this packet, when the capture took a full snapshot here
    full: CodePages = EMPTY_FULL
    # the core's registers from offset 0 up, only in captures of the sgx543
    regs: tuple[int, ...] = ()

    @property
    def kind_name(self) -> str:
        return KIND_NAMES.get(self.kind, f"kind{self.kind}")

    @property
    def body(self) -> Block:
        return self.blocks[0]

    def block(self, dva: int) -> Block | None:
        for b in self.blocks:
            if b.dva == dva:
                return b
        return None

    def pa_of(self, dva: int) -> int | None:
        """physical address of a device address, from a captured block or else the mmu mapping."""
        for b in self.blocks:
            if b.dva <= dva < b.dva + len(b.data):
                return b.pa + dva - b.dva
        return self.mapping.translate(dva)

    def code_base(self, index: int) -> int:
        """device address of USE_CODE_BASE[index]: bits 0-24 in 128 byte units."""
        return (self.code_bases[index] & 0x01FFFFFF) << 7

    def read(self, dva: int, n: int) -> bytes | None:
        """n bytes at a device address, from one captured block, the full snapshot or the code pages."""
        for b in self.blocks:
            if b.dva <= dva and dva + n <= b.dva + len(b.data):
                return b.data[dva - b.dva:dva - b.dva + n]
        if self.full.pages:
            data = self.full.read(dva, n)
            if data is not None:
                return data
        return self.code.read(dva, n)

    def words(self) -> list[int]:
        data = self.body.data
        return list(struct.unpack_from(f"<{len(data) // 4}I", data))


@dataclass(frozen=True)
class Surface:
    name: str
    pa: int
    size: int

    @staticmethod
    def parse(spec: str) -> Surface:
        """name=pa:size, numbers in any python integer syntax."""
        try:
            name, rest = spec.split("=", 1)
            pa, size = rest.split(":", 1)
            return Surface(name, int(pa, 0), int(size, 0))
        except ValueError as exc:
            raise ValueError(f"surface spec {spec!r} is not name=pa:size") from exc

    def contains(self, pa: int) -> bool:
        return self.pa <= pa < self.pa + self.size


def parse(blob: bytes) -> list[Record]:
    """parses a whole capture; a record cut short by a killed boot ends the list."""
    if not blob.startswith(FILE_MAGIC):
        raise DumpError("not an sgx dump (bad file magic)")
    records: list[Record] = []
    mapping = EMPTY_MAPPING
    code = EMPTY_CODE
    bases: tuple[int, ...] = (0,) * USE_CODE_BASES
    full = EMPTY_FULL
    regs: tuple[int, ...] = ()
    off = len(FILE_MAGIC)
    while off + 12 <= len(blob):
        if struct.unpack_from("<I", blob, off)[0] == BASE_MAGIC:
            if off + 8 + USE_CODE_BASES * 4 > len(blob):
                return records
            bases = struct.unpack_from(f"<{USE_CODE_BASES}I", blob, off + 8)
            off += 8 + USE_CODE_BASES * 4
            continue
        if struct.unpack_from("<I", blob, off)[0] == PAGE_MAGIC:
            if off + 20 + PAGE > len(blob):
                return records
            _, _, dva, pa_lo, pa_hi = struct.unpack_from("<5I", blob, off)
            # a new snapshot per change keeps earlier records' view of the code intact
            code = CodePages({**code.pages, dva: (pa_lo | pa_hi << 32, blob[off + 20:off + 20 + PAGE])})
            off += 20 + PAGE
            continue
        if struct.unpack_from("<I", blob, off)[0] == FULL_MAGIC:
            _, _, count = struct.unpack_from("<3I", blob, off)
            if off + 12 + count * (12 + PAGE) > len(blob):
                return records
            pages: dict[int, tuple[int, bytes]] = {}
            pos = off + 12
            for _ in range(count):
                dva, pa_lo, pa_hi = struct.unpack_from("<3I", blob, pos)
                pages[dva] = (pa_lo | pa_hi << 32, blob[pos + 12:pos + 12 + PAGE])
                pos += 12 + PAGE
            full = CodePages(pages)
            off = pos
            continue
        if struct.unpack_from("<I", blob, off)[0] == REGS_MAGIC:
            _, _, count = struct.unpack_from("<3I", blob, off)
            if off + 12 + count * 4 > len(blob):
                return records
            regs = struct.unpack_from(f"<{count}I", blob, off + 12)
            off += 12 + count * 4
            continue
        if struct.unpack_from("<I", blob, off)[0] == MAP_MAGIC:
            _, kick, count = struct.unpack_from("<3I", blob, off)
            if off + 12 + count * 8 > len(blob):
                return records
            pairs = struct.unpack_from(f"<{count * 2}I", blob, off + 12)
            mapping = Mapping(kick, dict(zip(pairs[0::2], pairs[1::2])))
            off += 12 + count * 8
            continue
        if off + 20 > len(blob):
            return records
        magic, kind, kick, packet, nblocks = struct.unpack_from("<5I", blob, off)
        if magic != RECORD_MAGIC:
            raise DumpError(f"bad record magic 0x{magic:08x} at file offset 0x{off:x}")
        pos = off + 20
        blocks: list[Block] = []
        for _ in range(nblocks):
            if pos + 20 > len(blob):
                return records
            dva, depth, pa_lo, pa_hi, length = struct.unpack_from("<5I", blob, pos)
            pos += 20
            if pos + length > len(blob):
                return records
            blocks.append(Block(dva, depth, pa_lo | pa_hi << 32, blob[pos:pos + length]))
            pos += length
        if not blocks or blocks[0].dva != packet:
            raise DumpError(f"record at file offset 0x{off:x} does not start with its packet")
        records.append(Record(kind, kick, packet, tuple(blocks), len(records), mapping, code, bases, full, regs))
        full = EMPTY_FULL
        off = pos
    return records


def _annotate(rec: Record, value: int, surfaces: list[Surface]) -> str:
    pa = rec.pa_of(value)
    if pa is None:
        return ""
    names = [s.name for s in surfaces if s.contains(pa)]
    return f"-> pa 0x{pa:09x}" + (f" [{', '.join(names)}]" if names else "")


def format_record(rec: Record, surfaces: list[Surface] | None = None, zeros: bool = False) -> str:
    """one packet as annotated words; zero words are left out unless asked for."""
    surfaces = surfaces or []
    known = KNOWN_FIELDS.get(rec.kind, {})
    lines = [f"#{rec.index} {rec.kind_name} packet 0x{rec.packet:08x} kick {rec.kick} "
             f"size 0x{len(rec.body.data):x}, {len(rec.blocks) - 1} blocks"]
    for i, w in enumerate(rec.words()):
        off = i * 4
        if not w and not zeros and off not in known:
            continue
        notes = " ".join(n for n in (known.get(off, ""), _annotate(rec, w, surfaces)) if n)
        lines.append(f"  +0x{off:03x} 0x{w:08x}" + (f"  {notes}" if notes else ""))
    return "\n".join(lines)


def format_block(block: Block, width: int = 8) -> str:
    """hex words of a captured block, eight per line, skipping all zero lines."""
    lines = [f"  block 0x{block.dva:08x} pa 0x{block.pa:09x} depth {block.depth} len 0x{len(block.data):x}"]
    n = len(block.data) // 4
    words = struct.unpack_from(f"<{n}I", block.data)
    for start in range(0, n, width):
        row = words[start:start + width]
        if any(row):
            lines.append(f"    +0x{start * 4:03x} " + " ".join(f"{w:08x}" for w in row))
    return "\n".join(lines)


@dataclass
class WordStats:
    offset: int
    values: dict[int, int] = field(default_factory=dict)
    pointers: int = 0

    @property
    def distinct(self) -> int:
        return len(self.values)


def word_stats(records: list[Record]) -> list[WordStats]:
    """per packet offset: the values seen (with counts) and how often the word was a captured pointer."""
    stats: dict[int, WordStats] = defaultdict(lambda: WordStats(0))
    for rec in records:
        for i, w in enumerate(rec.words()):
            st = stats[i * 4]
            st.offset = i * 4
            st.values[w] = st.values.get(w, 0) + 1
            if w and rec.block(w) is not None:
                st.pointers += 1
    return [stats[k] for k in sorted(stats)]


def format_diff(records: list[Record], limit: int = 6) -> str:
    """which words vary across packets of one kind, and which hold device addresses."""
    if not records:
        return "no packets"
    known = KNOWN_FIELDS.get(records[0].kind, {})
    lines = [f"{len(records)} {records[0].kind_name} packets"]
    for st in word_stats(records):
        if st.distinct == 1 and next(iter(st.values)) == 0:
            continue
        common = sorted(st.values.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]
        vals = " ".join(f"{v:08x}x{c}" for v, c in common)
        more = f" (+{st.distinct - limit})" if st.distinct > limit else ""
        kind = "const" if st.distinct == 1 else f"{st.distinct} vals"
        ptr = f" ptr {st.pointers}/{len(records)}" if st.pointers else ""
        label = f"  {known[st.offset]}" if st.offset in known else ""
        lines.append(f"  +0x{st.offset:03x} {kind:>8}{ptr}: {vals}{more}{label}")
    return "\n".join(lines)


@dataclass(frozen=True)
class Hit:
    record: int
    block: int
    offset: int
    value: int
    pa: int
    surface: str


def search(records: list[Record], surfaces: list[Surface]) -> list[Hit]:
    """every word of every captured block that translates into one of the surfaces."""
    hits: list[Hit] = []
    for rec in records:
        for b in rec.blocks:
            n = len(b.data) // 4
            for i, w in enumerate(struct.unpack_from(f"<{n}I", b.data)):
                pa = rec.mapping.translate(w) if w else None
                if pa is None:
                    continue
                for surf in surfaces:
                    if surf.contains(pa):
                        hits.append(Hit(rec.index, b.dva, i * 4, w, pa, surf.name))
    return hits


def format_hits(hits: list[Hit]) -> str:
    if not hits:
        return "no words point into the surfaces"
    return "\n".join(f"#{h.record} block 0x{h.block:08x} +0x{h.offset:03x} 0x{h.value:08x} "
                     f"-> pa 0x{h.pa:09x} [{h.surface}]" for h in hits)
