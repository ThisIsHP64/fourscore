"""decodes the draws of a captured sgx535 render: the vdm control stream, the ta state blocks its state
programs forward, and the pixel programs and texture words those blocks name.

field layouts follow reference/powervr_sgx/docs/STATE.md (sgx545, mit licensed) where the sgx535
capture agrees with it; the sgx535 differences (16x16 te tiles, pixel pds exec base, texture words)
are in docs/sgx535.md "Phase 5a". the renderer in qemu/hw/arm/s5l8930/sgx/ mirrors these layouts.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field

from . import pds
from .sgxdump import PAGE, Record
from .sgxprog import (DOUTU, VDM_STREAM_WORD, Reader, UsseTask, doutu_tasks, read_pds, render_programs,
                      vdm_state_data_words, vdm_vertex_data_words)

# EUR_CR_PDS_EXEC_BASE as the gl driver's pixel programs need it; the hle never sees the register
PIXEL_PDS_BASE = 0x8C000000
VDM_END = 0xC0000000
VDM_MAX_WORDS = 0x4000
DOUTI = 2
DOUTD = 3
DOUTT = 4
PRIMITIVES = {0: "list", 1: "lines", 2: "points", 3: "strip"}
DEPTH_COMPARE = ("never", "less", "equal", "lequal", "greater", "notequal", "gequal", "always")
PASS_TYPES = {0: "opaque", 1: "translucent", 2: "translucent+discard", 3: "viewport",
              4: "punch-through", 5: "depth-only"}
TEX_LAYOUTS = {0: "twiddled", 2: "cube", 3: "linear", 6: "strided"}
# 0x07 is not in the sgx545 notes: the home screen icon labels are a two channel texture (byte 0 luminance, byte 1
# alpha, rows of 4 * pitch bytes) with that code
TEX_FORMATS = {0x02: "argb4444", 0x04: "argb1555", 0x05: "rgb565", 0x07: "la88x", 0x0C: "bgra8888", 0x0D: "rgba8888",
               0x19: "a8", 0x1A: "l8", 0x1B: "la88"}
# ta state block header bits in block order, with their word counts (STATE.md section 3)
HEADER_GROUPS = (
    (0x1, "ispa", 1), (0x2, "ispb", 1), (0x4, "ispc", 1),
    (0x8, "ispa2", 1), (0x10, "ispb2", 1), (0x20, "ispc2", 1),
    (0x40, "pds", 3), (0x80, "region", 2), (0x100, "viewport", 6), (0x200, "zero", 1),
    (0x400, "output_select", 1), (0x800, "wclamp", 1), (0x1000, "mte", 1),
    (0x4000, "tsp", 2),
)
KNOWN_HEADER_BITS = sum(bit for bit, _, _ in HEADER_GROUPS) | 0x8000


def _u32(read: Reader, addr: int) -> int | None:
    raw = read(addr, 4)
    return None if raw is None else int(struct.unpack("<I", raw)[0])


def _f32(word: int) -> float:
    return float(struct.unpack("<f", struct.pack("<I", word))[0])


@dataclass(frozen=True)
class TextureState:
    """the four doutt words of one sample, sgx535 layout."""

    words: tuple[int, int, int, int]

    @property
    def width(self) -> int:
        if self.layout == 0:  # twiddled: log2 of the size, the settings pinstripe is T1 0c0a0001 (1024 x 2)
            return 1 << (self.words[1] >> 16 & 0xF)
        return (self.words[1] >> 12 & 0xFFF) + 1

    @property
    def height(self) -> int:
        if self.layout == 0:
            return 1 << (self.words[1] & 0xF)
        return (self.words[1] & 0xFFF) + 1

    @property
    def format(self) -> int:
        return self.words[1] >> 24 & 0x1F

    @property
    def layout(self) -> int:
        return self.words[1] >> 29

    @property
    def address(self) -> int:
        return self.words[2]

    @property
    def pitch(self) -> int:
        """texels per row of a linear texture: t0 b0-7 and b17-20 hold pitch - 1 (sgx535, capture:
        639, 191, 55 and 3 for 640, 192, 54 and 2 texel wide textures). bit 8 adds 256 (284 texels wide,
        t0 83e0011f, pitch 288) and b17-20 add 256 each (520 wide, 83e4000f, pitch 528); a word with both
        has not been seen."""
        t0 = self.words[0]
        return (t0 & 0xFF) + ((t0 >> 8 & 1) << 8) + ((t0 >> 17 & 0xF) << 8) + 1

    @property
    def min_linear(self) -> bool:
        return bool(self.words[0] >> 10 & 1)

    @property
    def mag_linear(self) -> bool:
        return bool(self.words[0] >> 12 & 1)

    def describe(self) -> str:
        fmt = TEX_FORMATS.get(self.format, f"fmt{self.format:#x}")
        lay = TEX_LAYOUTS.get(self.layout, f"layout{self.layout}")
        pitch = f" pitch {self.pitch}" if self.layout == 3 else ""
        filt = f"min {'linear' if self.min_linear else 'nearest'} mag {'linear' if self.mag_linear else 'nearest'}"
        return (f"{self.width}x{self.height} {fmt} {lay}{pitch} at {self.address:#010x} {filt}  "
                + " ".join(f"{w:08x}" for w in self.words))


@dataclass(frozen=True)
class PixelProgram:
    """a pixel pds program named by a ta state block, with what its douts send."""

    addr: int
    rows: int
    program: pds.PdsProgram | None
    tasks: list[UsseTask] = field(default_factory=list)
    doutu_w1: int | None = None
    iterators: list[tuple[int, int]] = field(default_factory=list)
    textures: list[TextureState] = field(default_factory=list)

    @staticmethod
    def from_word(word: int) -> tuple[int, int]:
        """(address, data rows) of a ta state block pds word."""
        return PIXEL_PDS_BASE + ((word & 0x03FFFFFF) << 4), word >> 26


def read_pixel_program(rec: Record, word: int) -> PixelProgram:
    addr, rows = PixelProgram.from_word(word)
    prog = read_pds(rec.read, addr, rows * 4)
    if prog is None:
        return PixelProgram(addr, rows, None)
    w1 = None
    for _, values in prog.douts(DOUTU):
        w1 = values[1]
    iters = [(v[0], v[1]) for _, v in prog.douts(DOUTI) if v[0] is not None and v[1] is not None]
    texs = []
    for _, v in prog.douts(DOUTT):
        t0, t1, t2, t3 = (v + [None] * 4)[:4]
        if t0 is not None and t1 is not None and t2 is not None and t3 is not None:
            texs.append(TextureState((t0, t1, t2, t3)))
    return PixelProgram(addr, rows, prog, doutu_tasks(prog, rec.read, rec.code_base), w1, iters, texs)


@dataclass(frozen=True)
class TaState:
    """a ta state block: the header and the groups it names, in block order."""

    addr: int
    header: int
    groups: dict[str, tuple[int, ...]]

    def word(self, name: str, n: int = 0) -> int | None:
        g = self.groups.get(name)
        return g[n] if g is not None and n < len(g) else None

    @property
    def unknown_header_bits(self) -> int:
        return self.header & ~KNOWN_HEADER_BITS & 0xFFFF

    def describe(self) -> list[str]:
        out = [f"ta state {self.addr:#010x} header {self.header:04x}"
               + (f"  unknown bits {self.unknown_header_bits:#x}" if self.unknown_header_bits else "")]
        ispa = self.word("ispa")
        if ispa is not None:
            out.append(f"  ispa {ispa:08x}: depth {DEPTH_COMPARE[ispa >> 22 & 7]}"
                       f"{' nowrite' if ispa >> 20 & 1 else ''}{' nocolor' if ispa >> 21 & 1 else ''}"
                       f" pass {PASS_TYPES.get(ispa >> 25 & 7, str(ispa >> 25 & 7))} obj {ispa >> 15 & 0xF}"
                       f" sref {ispa & 0xFF}")
        ispb = self.word("ispb")
        if ispb is not None:
            out.append(f"  ispb {ispb:08x}: mask {ispb >> 4 & 0xF:x} line {(ispb >> 8 & 0xFF) / 16}")
        ispc = self.word("ispc")
        if ispc is not None:
            stencil = "off" if ispc >> 25 & 7 == 7 and not ispc & 0xFFFF else f"func {ispc >> 25 & 7}"
            out.append(f"  ispc {ispc:08x}: stencil {stencil}")
        if "pds" in self.groups:
            sec, mid, pri = self.groups["pds"]
            out.append(f"  pds secondary {PixelProgram.from_word(sec)[0]:#010x} middle {mid:08x}"
                       f" primary {PixelProgram.from_word(pri)[0]:#010x}")
        if "region" in self.groups:
            r0, r1 = self.groups["region"]
            out.append(f"  region x {r0 >> 16 & 0x7FFF}..{r0 & 0x7FFF} y {r1 >> 16 & 0x7FFF}..{r1 & 0x7FFF}"
                       f"{'' if r0 >> 31 else ' (no clip)'}")
        if "viewport" in self.groups:
            out.append("  viewport " + " ".join(f"{_f32(w):g}" for w in self.groups["viewport"]))
        # the sgx535 words in these slots do not follow the sgx545 layout (06001000 where the sgx545 has
        # an output select of the form n << 16 | 0x3000), so they are shown raw
        raw = [f"{name} {self.groups[name][0]:08x}" for name in ("output_select", "wclamp", "mte") if name in self.groups]
        if raw:
            out.append("  " + " ".join(raw))
        if "tsp" in self.groups:
            t0, t1 = self.groups["tsp"]
            sizes = [t0 >> (3 * n) & 7 for n in range(10) if t0 >> (3 * n) & 7]
            out.append(f"  tsp {t0:08x} {t1:08x}: set sizes {sizes} f16 mask {t1:#x}")
        return out


def read_ta_state(read: Reader, addr: int) -> TaState | None:
    header = _u32(read, addr)
    if header is None or header >> 16:
        return None
    groups: dict[str, tuple[int, ...]] = {}
    pos = addr + 4
    for bit, name, count in HEADER_GROUPS:
        if not header & bit:
            continue
        raw = read(pos, count * 4)
        if raw is None:
            return None
        groups[name] = struct.unpack(f"<{count}I", raw)
        pos += count * 4
    return TaState(addr, header, groups)


@dataclass(frozen=True)
class StateEntry:
    """a vdm state program entry (type 4) or the ta terminate (type 6)."""

    offset: int
    word: int
    info: int
    program: pds.PdsProgram | None
    dmas: list[tuple[int, int]]
    ta: TaState | None

    @property
    def addr(self) -> int:
        return (self.word & 0x0FFFFFFF) << 4


@dataclass(frozen=True)
class Draw:
    """a six word vdm draw (STATE.md section 2)."""

    offset: int
    words: tuple[int, int, int, int, int, int]
    vertex_program: pds.PdsProgram | None
    vertex_tasks: list[UsseTask]
    streams: list[tuple[int, int]]

    @property
    def primitive(self) -> str:
        w = self.words[0]
        prim = w >> 26 & 3
        if prim == 0 and w >> 28 & 1:
            return "fan"
        return PRIMITIVES[prim]

    @property
    def count(self) -> int:
        return self.words[0] & 0x3FFFFF

    @property
    def index_addr(self) -> int:
        return self.words[1] & ~3

    @property
    def index_size(self) -> int:
        return 4 if self.words[2] >> 24 & 1 else 2

    @property
    def vertex_pds(self) -> int:
        return (self.words[4] & 0x0FFFFFFF) << 4

    @property
    def vertices_per_task(self) -> int:
        return (self.words[4] >> 28) + 1

    @property
    def output_dwords(self) -> int:
        """vertex outputs, rounded up to whole 4 dword units."""
        return (self.words[5] >> 24) * 4


@dataclass
class RenderDraws:
    """one render's vdm stream decoded: the entries in order, and the stream's end."""

    entries: list[StateEntry | Draw]
    ended: bool
    unknown: list[tuple[int, int]]


def _dmas(prog: pds.PdsProgram) -> list[tuple[int, int]]:
    return [(v[0], v[1]) for _, v in prog.douts(DOUTD) if v[0] is not None and v[1] is not None]


def walk_render(rec: Record) -> RenderDraws:
    """decodes the vdm stream a render packet names (word +0x25c), up to its terminate word."""
    start = rec.body.word(VDM_STREAM_WORD)
    out = RenderDraws([], False, [])
    if not start:
        return out
    pos = start
    while pos - start < VDM_MAX_WORDS * 4:
        word = _u32(rec.read, pos)
        if word is None:
            break
        if word == VDM_END:
            out.ended = True
            break
        kind = word >> 28
        if kind in (4, 6):
            info = _u32(rec.read, pos + 4) or 0
            prog = read_pds(rec.read, (word & 0x0FFFFFFF) << 4, vdm_state_data_words(info))
            dmas = _dmas(prog) if prog else []
            ta = read_ta_state(rec.read, dmas[0][0]) if kind == 4 and dmas else None
            out.entries.append(StateEntry(pos - start, word, info, prog, dmas, ta))
            pos += 8
        elif word >> 31:
            raw = rec.read(pos, 24)
            if raw is None:
                break
            words = struct.unpack("<6I", raw)
            vprog = read_pds(rec.read, (words[4] & 0x0FFFFFFF) << 4, vdm_vertex_data_words(words[5]))
            tasks = doutu_tasks(vprog, rec.read, rec.code_base) if vprog else []
            out.entries.append(Draw(pos - start, words, vprog, tasks, _dmas(vprog) if vprog else []))
            pos += 24
        else:
            out.unknown.append((pos - start, word))
            break
    return out


def read_indices(rec: Record, draw: Draw) -> list[int] | None:
    raw = rec.read(draw.index_addr, draw.count * draw.index_size)
    if raw is None:
        return None
    fmt = "H" if draw.index_size == 2 else "I"
    return list(struct.unpack(f"<{draw.count}{fmt}", raw))


def format_render_draws(rec: Record) -> str:
    rd = walk_render(rec)
    lines = [f"render {rec.index} kick {rec.kick}: {len(rd.entries)} entries, "
             f"{sum(isinstance(e, Draw) for e in rd.entries)} draws"
             + ("" if rd.ended else ", no terminate word reached")]
    for entry in rd.entries:
        if isinstance(entry, StateEntry):
            dmas = " ".join(f"{a:#010x}/{(c & 0xFF) + 1}dw" for a, c in entry.dmas)
            lines.append(f"+{entry.offset:04x} state {entry.addr:#010x} info {entry.info:08x} dma {dmas}")
            if entry.ta is not None:
                lines += ["  " + line for line in entry.ta.describe()]
                if "pds" in entry.ta.groups:
                    pix = read_pixel_program(rec, entry.ta.groups["pds"][2])
                    lines += ["  " + line for line in _describe_pixel(pix)]
        else:
            idx = read_indices(rec, entry)
            shown = "" if idx is None else " indices " + " ".join(str(i) for i in idx[:12]) \
                + (" ..." if len(idx) > 12 else "")
            lines.append(f"+{entry.offset:04x} draw {entry.primitive} x{entry.count} "
                         f"{entry.index_size * 8}-bit at {entry.index_addr:#010x}{shown}")
            streams = " ".join(f"{a:#010x}/{(c & 0xFF) + 1}dw->pa{c >> 8 & 0x1FFF}" for a, c in entry.streams)
            lines.append(f"  vertex pds {entry.vertex_pds:#010x} x{entry.vertices_per_task} per task, "
                         f"{entry.output_dwords} output dwords, streams {streams}")
            for task in entry.vertex_tasks:
                lines.append(f"  vertex usse {task.addr:#010x}"
                             + ("" if task.code else " (not captured)"))
    for off, word in rd.unknown:
        lines.append(f"+{off:04x} unknown word {word:08x}, walk stopped")
    return "\n".join(lines)


def _describe_pixel(pix: PixelProgram) -> list[str]:
    if pix.program is None:
        return [f"pixel pds {pix.addr:#010x} not captured"]
    out = [f"pixel pds {pix.addr:#010x} rows {pix.rows} doutu w1 "
           + ("?" if pix.doutu_w1 is None else f"{pix.doutu_w1:08x}")]
    # the sgx535 douti takes one word (its first source); the second source is the doutt's t0
    out += [f"  douti {a:08x}" for a, _ in pix.iterators]
    out += [f"  texture {t.describe()}" for t in pix.textures]
    for task in pix.tasks:
        if task.code is None:
            out.append(f"  usse {task.addr:#010x} not captured")
        else:
            out += [f"  usse {task.addr:#010x}: " + "; ".join(i.text for i in task.code)]
    return out


JOB_MAGIC = 0x4A584753  # "SGXJ"
JOB_VERSION = 3
JOB_VERSION_543 = 4
JOB_VERSION_543_TRANSFER = 5
BIF_TILE0_REG = 0xC0C
JOB_KIND_RENDER = 0
JOB_KIND_TRANSFER = 1
# packet word holding the 3d command block address (zls words, pixel event program)
CMD_BLOCK_WORD = 0x4C
# the bif tiling registers (EUR_CR_BIF_TILE0 to 9) iOS 5 programs at boot; captures do not record them
BIF_IOS5 = (0, 0x0BEFFE00, 0x0CFFFF00, 0, 0, 0, 0, 0, 0, 0)


class JobError(ValueError):
    """raised when a render cannot be exported for the offline replay tool."""


def _snapshot_pages(rec: Record) -> dict[int, bytearray]:
    """every page of the record's full snapshot, with its captured blocks laid over it."""
    pages = {dva: bytearray(data) for dva, (_, data) in rec.full.pages.items()}
    for block in rec.blocks:
        for off in range(0, len(block.data)):
            addr = block.dva + off
            page = pages.get(addr & ~(PAGE - 1))
            if page is not None:
                page[addr & (PAGE - 1)] = block.data[off]
    return pages


def _export_job_543(rec: Record) -> bytes:
    """an iphone 5 render or transfer: magic, version 4 or 5, packet, 16 use code base registers, 10 bif tiling
    registers, page count and the pages. the replay reads everything else from the packet."""
    version = JOB_VERSION_543_TRANSFER if rec.kind_name == "transfer" else JOB_VERSION_543
    pages = _snapshot_pages(rec)
    first = BIF_TILE0_REG // 4
    out = bytearray(struct.pack("<III", JOB_MAGIC, version, rec.packet))
    out += struct.pack("<16I", *rec.code_bases)
    out += struct.pack("<10I", *rec.regs[first:first + 10])
    out += struct.pack("<I", len(pages))
    for dva in sorted(pages):
        out += struct.pack("<I", dva) + bytes(pages[dva])
    return bytes(out)


def export_job(rec: Record) -> bytes:
    """a self contained job for sgx-replay: a render (its vdm stream, 3d command block and end of tile state)
    or a transfer (its packet, which the replay decodes itself), the usse code bases, the bif tiling registers
    and every page the capture holds at the packet. layout, little endian: magic, version 3, kind (0 render,
    1 transfer), vdm start or transfer packet, 3d command block address (0 for a transfer), pbe word 0-3,
    16 code bases (device addresses), 10 bif tiling registers, page count, then per page the device address
    and 4096 bytes."""
    if not rec.full.pages:
        raise JobError("the packet has no full memory snapshot (capture with dump-full)")
    if rec.regs:
        return _export_job_543(rec)
    if rec.kind_name == "transfer":
        kind, word_a, cmd, pbe = JOB_KIND_TRANSFER, rec.packet, 0, [0, 0, 0, 0]
    else:
        progs = render_programs(rec)
        start = rec.body.word(VDM_STREAM_WORD)
        if progs is None or not start or len(progs.pbe) < 4 or any(w is None for w in progs.pbe[:4]):
            raise JobError("the render's vdm stream or end of tile state cannot be found")
        kind, word_a, cmd = JOB_KIND_RENDER, start, rec.body.word(CMD_BLOCK_WORD) or 0
        pbe = [w or 0 for w in progs.pbe[:4]]
    pages = _snapshot_pages(rec)
    out = bytearray(struct.pack("<IIIII", JOB_MAGIC, JOB_VERSION, kind, word_a, cmd))
    out += struct.pack("<4I", *pbe)
    out += struct.pack("<16I", *[rec.code_base(i) for i in range(16)])
    out += struct.pack("<10I", *BIF_IOS5)
    out += struct.pack("<I", len(pages))
    for dva in sorted(pages):
        out += struct.pack("<I", dva) + bytes(pages[dva])
    return bytes(out)
