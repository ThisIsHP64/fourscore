"""finds sgx535 programs: the microkernel usse programs in the kext, and the pds / usse programs a
captured render reaches through its vdm control stream (packet word +0x25c) and its pixel event
(3d command block +0x54), down to the end of tile program that holds the render target."""

from __future__ import annotations

import re
import struct
from collections.abc import Callable
from dataclasses import dataclass

from . import pds, usse
from .macho import MachO
from .sgxdump import Record

# the five microkernel programs in AppleSGX535 __data: (name, kernel address, length), docs/sgx535.md
UKERNEL_PROGRAMS = (
    ("ukernel0", 0x8090F0B0, 0x5AB8),
    ("ukernel1", 0x80914B70, 0x5848),
    ("ukernel2", 0x8091A3C0, 0x6238),
    ("ukernel3", 0x80920600, 0x52B8),
    ("ukernel4", 0x809258C0, 0x3738),
)
VDM_STREAM_WORD = 0x25C
# vdm entry types whose first word is a pds program address >> 4
VDM_PROGRAM_TYPES = (4, 6, 7)

Reader = Callable[[int, int], bytes | None]


class ProgError(ValueError):
    """raised when a program cannot be located in the given image."""


def kext_programs(kernelcache: bytes) -> list[tuple[str, int, bytes]]:
    """the microkernel usse programs from a decrypted n90 9b208 kernelcache."""
    macho = MachO.parse(kernelcache)
    out = []
    for name, va, size in UKERNEL_PROGRAMS:
        for seg in macho.segments:
            if seg.filesize and seg.vmaddr <= va and va + size <= seg.vmaddr + seg.filesize:
                off = seg.fileoff + va - seg.vmaddr
                out.append((name, va, kernelcache[off:off + size]))
                break
        else:
            raise ProgError(f"{name} at {va:#x} is not in a file backed segment of this kernelcache")
    return out


@dataclass(frozen=True)
class VdmEntry:
    """one word pair of the vdm control stream."""

    offset: int
    word: int
    info: int

    @property
    def kind(self) -> int:
        return self.word >> 28

    @property
    def program(self) -> int | None:
        """device address of the pds program a state (4, 6) or vertex fetch (7) entry names."""
        return (self.word & 0x0FFFFFFF) << 4 if self.kind in VDM_PROGRAM_TYPES else None


def walk_vdm(read: Reader, start: int, max_pairs: int = 1024) -> list[VdmEntry]:
    """reads word pairs from start until a zero pair or memory that was not captured."""
    out = []
    for i in range(max_pairs):
        raw = read(start + i * 8, 8)
        if raw is None:
            break
        word, info = struct.unpack("<II", raw)
        if word == 0 and info == 0:
            break
        out.append(VdmEntry(i * 8, word, info))
    return out


def format_vdm(entries: list[VdmEntry]) -> str:
    lines = []
    for e in entries:
        prog = f"  program {e.program:#010x}" if e.program is not None else ""
        lines.append(f"+{e.offset:04x}: {e.word:08x} {e.info:08x}  type {e.kind:x}{prog}")
    return "\n".join(lines)


# the render packet word that points at the 3d command block, and the pixel event fields in that block
RENDER_CMD_WORD = 0x4C
PIXEL_EVENT_ADDR = 0x54
PIXEL_EVENT_ROWS = 0x58
# the vdm info word after a program pointer sizes its data segment in 16 byte rows: bits 0-6 for a vertex
# fetch, bits 26-31 for a state program. 3 rows (ds0 8, ds1 4) is the common size and stands in for zero
VDM_DATA_WORDS = 12
PDS_CODE_BYTES = 0x100
USSE_MAX_INSNS = 32
DOUTU = 5
_EMIT_T0 = re.compile(r"emit\.t0 (\S+), (\S+),")


def usse_address(code_base: Callable[[int], int], w0: int) -> int:
    """device address of the usse code a doutu starts: the low nibble picks a USE_CODE_BASE register and the
    offset from it counts 16 byte units, bits 0-10 in word bits 8-18 and bits 11-14 in word bits 4-7 (clear for
    an offset under 32 KB). bits 19 and up are flags: pixel programs set 0x0010xxxx or 0x0018xxxx (0x00186b02
    names 0x940006b0, a valid program, while 0x940086b0 is unmapped), state programs 0x0020xxxx. the offset
    grows with the guest's code heap: 0x00026502 names base + 0x2650, 0x00006313 base + 0x8630 (a pbe emit;
    consecutive pixel events count 0x00074203, 0x0007ec03, 0x00006313)."""
    return code_base(w0 & 0xF) + ((w0 >> 8 & 0x7FF) << 4 | (w0 >> 4 & 0xF) << 15)


def vdm_vertex_data_words(info: int) -> int:
    """data words of the vertex fetch program a draw's word 5 describes (5 rows once it has four streams)."""
    rows = info & 0x7F
    return rows * 4 if rows else VDM_DATA_WORDS


def vdm_state_data_words(info: int) -> int:
    """data words of the state program a vdm state entry's info word describes."""
    rows = info >> 26 & 0x3F
    return rows * 4 if rows else VDM_DATA_WORDS


def read_pds(read: Reader, addr: int, data_words: int) -> pds.PdsProgram | None:
    """the program at addr, taking as much code as was captured after its data segment."""
    code_off = (data_words * 4 + 15) & ~15
    for size in range(code_off + PDS_CODE_BYTES, code_off, -16):
        raw = read(addr, size)
        if raw is not None:
            return pds.decode_program(raw, data_words)
    return None


def read_usse(read: Reader, addr: int, max_insns: int = USSE_MAX_INSNS) -> list[usse.Insn] | None:
    """the instructions from addr up to and including the first one with the end flag."""
    for n in range(max_insns, 0, -1):
        raw = read(addr, n * 8)
        if raw is None:
            continue
        out: list[usse.Insn] = []
        for insn in usse.decode_program(raw):
            out.append(insn)
            if insn.end:
                break
        return out
    return None


def pbe_words(insns: list[usse.Insn]) -> list[int | None]:
    """the words an end of tile program emits to the pixel back end: each emit.t0 sends its first two
    sources, so the program's limm loads give their values (None for a register no limm set)."""
    regs: dict[str, int] = {}
    out: list[int | None] = []
    for insn in insns:
        load = usse.limm(insn)
        if load is not None:
            regs[load[0]] = load[1]
            continue
        m = _EMIT_T0.match(insn.text)
        if m:
            out += [regs.get(m.group(1)), regs.get(m.group(2))]
    return out


@dataclass(frozen=True)
class UsseTask:
    """one doutu of a pds program: its task word and the usse code it starts."""

    w0: int
    addr: int
    code: list[usse.Insn] | None


@dataclass(frozen=True)
class RenderPrograms:
    """the pixel event of one render and the tasks it can start; pbe is the end of tile state."""

    pixel_event: int
    program: pds.PdsProgram
    tasks: list[UsseTask]
    pbe: list[int | None]

    @property
    def target(self) -> int | None:
        """device address of the surface the render writes: pbe word 3 (the swap buffers' 0xe0xxxxxx)."""
        return self.pbe[3] if len(self.pbe) > 3 else None


def doutu_tasks(prog: pds.PdsProgram, read: Reader, code_base: Callable[[int], int]) -> list[UsseTask]:
    tasks = []
    for _, values in prog.douts(DOUTU):
        w0 = values[0]
        if w0 is None:
            continue
        addr = usse_address(code_base, w0)
        tasks.append(UsseTask(w0, addr, read_usse(read, addr)))
    return tasks


def render_programs(rec: Record) -> RenderPrograms | None:
    """follows packet -> 3d command block -> pixel event pds program -> its doutu tasks."""
    cmd = rec.body.word(RENDER_CMD_WORD)
    if not cmd:
        return None
    pe_addr = _read_word(rec.read, cmd + PIXEL_EVENT_ADDR)
    rows = _read_word(rec.read, cmd + PIXEL_EVENT_ROWS)
    if not pe_addr or not rows:
        return None
    prog = read_pds(rec.read, pe_addr, rows * 4)
    if prog is None:
        return None
    tasks = doutu_tasks(prog, rec.read, rec.code_base)
    pbe: list[int | None] = []
    for task in tasks:
        words = pbe_words(task.code or [])
        if len(words) > len(pbe):
            pbe = words
    return RenderPrograms(pe_addr, prog, tasks, pbe)


def vdm_programs(rec: Record) -> list[tuple[VdmEntry, pds.PdsProgram | None]]:
    """each program entry of the render's vdm control stream with its decoded pds program."""
    start = rec.body.word(VDM_STREAM_WORD)
    if not start:
        return []
    out: list[tuple[VdmEntry, pds.PdsProgram | None]] = []
    # a draw is three pairs and its vertex pointer the third; its top nibble counts vertices per task, so a
    # 4 there is a vertex fetch, not a state entry
    draw_pairs_left = 0
    for e in walk_vdm(rec.read, start):
        vertex = e.kind == 7
        if draw_pairs_left:
            draw_pairs_left -= 1
            vertex = vertex or draw_pairs_left == 0
        elif e.word >> 31:
            draw_pairs_left = 2
            continue
        if e.program is None:
            continue
        words = vdm_vertex_data_words(e.info) if vertex else vdm_state_data_words(e.info)
        out.append((e, read_pds(rec.read, e.program, words)))
    return out


def _read_word(read: Reader, addr: int) -> int | None:
    raw = read(addr, 4)
    return None if raw is None else int(struct.unpack("<I", raw)[0])


def _hex(v: int | None) -> str:
    return "?" if v is None else f"{v:#010x}"


def format_task(task: UsseTask) -> str:
    head = f"doutu {task.w0:#010x} -> usse {task.addr:#010x}"
    if task.code is None:
        return head + "  (code not captured)"
    return "\n".join([head] + ["  " + usse.format_insn(i) for i in task.code])


def format_render(rec: Record) -> str:
    """the pixel event, its usse tasks and the vdm stream's pds programs of one render record."""
    lines = [f"render {rec.index} kick {rec.kick} packet {rec.packet:#010x}"]
    rp = render_programs(rec)
    if rp is None:
        lines.append("pixel event: not captured")
    else:
        lines.append(f"pixel event pds {rp.pixel_event:#010x}  target {_hex(rp.target)}  pbe "
                     + " ".join(_hex(w) for w in rp.pbe))
        lines.append(pds.format_program(rp.program))
        lines += [format_task(t) for t in rp.tasks]
    seen: set[int] = set()
    for entry, prog in vdm_programs(rec):
        lines.append(f"vdm +{entry.offset:04x}: {entry.word:08x} {entry.info:08x}")
        if entry.program in seen:
            continue
        seen.add(entry.program or 0)
        if prog is None:
            lines.append("  (program not captured)")
            continue
        lines += ["  " + line for line in pds.format_program(prog).splitlines()]
        lines += ["  " + line for t in doutu_tasks(prog, rec.read, rec.code_base)
                  for line in format_task(t).splitlines()]
    return "\n".join(lines)


def format_targets(records: list[Record]) -> str:
    """one line per render: the surface its end of tile program writes and where the mmu puts it."""
    lines = []
    for rec in records:
        rp = render_programs(rec)
        target = rp.target if rp else None
        pa = rec.pa_of(target) if target is not None else None
        lines.append(f"{rec.index:5d} kick {rec.kick:6d}  target {_hex(target)}  pa {_hex(pa)}")
    return "\n".join(lines)
