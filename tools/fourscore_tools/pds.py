"""pds (programmable data sequencer) instruction decoder for the sgx535.

follows the sgx545 description in reference/powervr_sgx-docs/PDS.md (mit licensed) for the
instruction set. the data segment differs: on the sgx535 (captured ios 5 gl programs) it alternates
eight ds0 words and eight ds1 words, not the sgx545's two-at-a-time interleave, and the code follows at
the next 16 byte boundary as a run of 32 bit instructions ending in halt (af000000). the text
notation is the reference's, so listings can be compared with it line by line.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass

HALT = 0xAF000000
DOUT_NAMES = {2: "douti", 3: "doutd", 4: "doutt", 5: "doutu", 6: "douta"}
ALU_NAMES = {(4, 0): "add", (6, 0): "mul16", (0xC, 1): "and", (0xC, 0): "or", (0xD, 0): "xor"}
# bits each form never sets on the sgx545; a set one is reported as unexplained
RESERVED = {"tst": 0x080000FF, "bra": 0x08000000, "alu": 0x00000180}
# the interleave chunk of the sgx535 data segment, and the ds0 words of a segment of 12 or 16 words
DS_CHUNK_WORDS = 8
DS0_WORDS = 8


class PdsError(ValueError):
    """raised for code that cannot be split into 32 bit instructions."""


@dataclass(frozen=True)
class PdsInsn:
    index: int
    word: int
    text: str
    unexplained: int
    halt: bool
    target: int | None = None
    # a dout's four source words in order, as (bank, word): bank 0 is ds0 (inputs from word 0x40), 1 is ds1
    sources: tuple[tuple[int, int], ...] = ()
    dest: int | None = None


def _num(n: int) -> str:
    return str(n) if n < 10 else f"{n:#x}"


def u_reg(u: int) -> str:
    """unified numbering, 32 bit units: ds0 below 0x40, ds1 below 0x80, inputs above."""
    if u < 0x40:
        return f"ds0[{_num(u)}]"
    if u < 0x80:
        return f"ds1[{_num(u - 0x40)}]"
    return f"in{_num(u - 0x80)}"


def s1_reg(field: int) -> str:
    """ds0 side, 16 bit units; ds0 words 0x40 and up are the inputs."""
    word = field >> 1
    base = f"in{_num(word - 0x40)}" if word >= 0x40 else f"ds0[{_num(word)}]"
    return base + (".hi" if field & 1 else "")


def s2_reg(field: int) -> str:
    """ds1 side, 16 bit units."""
    return f"ds1[{_num(field >> 1)}]" + (".hi" if field & 1 else "")


def _row_word(bank: int, n: int) -> str:
    if bank == 0:
        return f"in{_num(n - 0x40)}" if n >= 0x40 else f"ds0[{_num(n)}]"
    return f"ds1[{_num(n)}]"


def decode(word: int, index: int = 0) -> PdsInsn:
    op = word >> 28
    s = word >> 27 & 1
    cc = word >> 24 & 7
    pred = "(p0) " if cc == 0 else ""
    cc_suffix = "" if cc in (0, 7) else f".cc{cc}"
    if op in (0, 2):
        src1_row, src2_row = word >> 18 & 0x3F, word >> 13 & 0x1F
        swizzle, dest = word >> 5 & 0xFF, word & 0x1F
        selects = [swizzle >> 6 & 3, swizzle >> 4 & 3, swizzle >> 2 & 3, swizzle & 3]
        slots = [(0, src1_row * 2), (0, src1_row * 2 + 1), (1, src2_row * 2), (1, src2_row * 2 + 1)]
        sources = tuple(slots[sel] for sel in selects)
        mnem = DOUT_NAMES.get(dest, f"dout{dest}") + (".x2" if op == 2 else "") + (".s27" if s else "") + cc_suffix
        text = f"{pred}{mnem} " + ", ".join(_row_word(*src) for src in sources)
        if src1_row and not any(sel < 2 for sel in selects):
            text += f"  [r1={_num(src1_row)}]"
        if src2_row and not any(sel >= 2 for sel in selects):
            text += f"  [r2={_num(src2_row)}]"
        # only dout targets 2-6 are known; others are flagged so data words are not mistaken for code
        return PdsInsn(index, word, text, 0 if dest in DOUT_NAMES else 0x1F, False, None, sources, dest)
    if (op, s) in ALU_NAMES or op in (4, 6, 0xC, 0xD):
        name = ALU_NAMES.get((op, s), f"op{op:#x}.s{s}")
        src1, src2, dst = word >> 16 & 0xFF, word >> 9 & 0x7F, word & 0x7F
        text = f"{pred}{name}{cc_suffix} {u_reg(dst)}, {s1_reg(src1)}, {s2_reg(src2)}"
        return PdsInsn(index, word, text, word & RESERVED["alu"], False)
    if op == 8:
        sel = word >> 8 & 1
        src = s2_reg(word >> 9 & 0x7F) if sel else s1_reg(word >> 16 & 0xFF)
        unused = (word >> 16 & 0xFF) << 16 if sel else (word >> 9 & 0x7F) << 9
        return PdsInsn(index, word, f"{pred}tst{cc_suffix} {src}", (word & RESERVED["tst"]) | unused, False)
    if op == 9:
        target = word & 0xFFFFFF
        return PdsInsn(index, word, f"{pred}bra{cc_suffix} #{_num(target)}", word & RESERVED["bra"], False, target)
    if op == 0xF:
        src_u, amount, dst_u = word >> 16 & 0xFF, word >> 8 & 0xFF, word & 0xFF
        name = "shr" if s else "shl"
        return PdsInsn(index, word, f"{pred}{name}{cc_suffix} {u_reg(dst_u)}, {u_reg(src_u)}, #{_num(amount)}", 0, False)
    if word == HALT:
        return PdsInsn(index, word, "halt", 0, True)
    return PdsInsn(index, word, f".word {word:#010x}  [op={op:#x} s={s} cc={cc}]", word, op == 0xA)


@dataclass(frozen=True)
class PdsProgram:
    """a decoded program: its data segment as the two banks, and the code."""

    ds0: list[int]
    ds1: list[int]
    code: list[PdsInsn]

    def value(self, source: tuple[int, int]) -> int | None:
        """a data word a dout reads; None for inputs and the registers programs compute (0x30 up)."""
        bank, n = source
        words = self.ds0 if bank == 0 else self.ds1
        return words[n] if n < len(words) else None

    def douts(self, dest: int) -> list[tuple[PdsInsn, list[int | None]]]:
        """each dout to dest (5 = doutu) with the values of its source words."""
        return [(i, [self.value(s) for s in i.sources]) for i in self.code if i.dest == dest]


def split_data(words: list[int]) -> tuple[list[int], list[int]]:
    """the sgx535 data segment: eight ds0 words, eight ds1 words, then the next eight of each. a 12 word
    segment is ds0[0..7] and ds1[0..3]; a four stream vertex fetch has 20, with its doutu words in ds0[8..9]
    after ds1[0..7]."""
    ds0: list[int] = []
    ds1: list[int] = []
    for i in range(0, len(words), DS_CHUNK_WORDS):
        (ds1 if i // DS_CHUNK_WORDS % 2 else ds0).extend(words[i:i + DS_CHUNK_WORDS])
    return ds0, ds1


def decode_code(data: bytes, max_words: int | None = None) -> list[PdsInsn]:
    """decodes from the start of code up to and including the last halt that ends straight line code."""
    if len(data) % 4:
        raise PdsError(f"code length {len(data)} is not a multiple of 4")
    words = [w for (w,) in struct.iter_unpack("<I", data)][:max_words]
    out: list[PdsInsn] = []
    furthest = 0
    for i, w in enumerate(words):
        insn = decode(w, i)
        out.append(insn)
        if insn.target is not None:
            furthest = max(furthest, insn.target)
        if insn.halt and i >= furthest:
            break
    return out


def decode_program(data: bytes, data_words: int) -> PdsProgram:
    """data_words is the data segment size in dwords (ds0 and ds1); the code starts at the next 16
    byte boundary."""
    code_off = (data_words * 4 + 15) & ~15
    if code_off > len(data):
        raise PdsError(f"data segment of {data_words} words runs past the {len(data)} bytes given")
    words = [w for (w,) in struct.iter_unpack("<I", data[:data_words * 4])]
    ds0, ds1 = split_data(words)
    return PdsProgram(ds0, ds1, decode_code(data[code_off:]))


def find_code_start(data: bytes, max_rows: int = 16) -> int | None:
    """guesses the data segment size (in 16 byte rows) as the smallest one whose code parses to a halt
    with every word explained; returns the byte offset of the code. the search starts past ds0, since
    unused data words keep stale code from earlier programs at the same address."""
    for rows in range(DS0_WORDS // 4, max_rows + 1):
        off = rows * 16
        if off >= len(data):
            break
        code = decode_code(data[off:])
        if code and code[-1].halt and not any(i.unexplained for i in code) \
                and not any(i.text.startswith(".word") for i in code):
            return off
    return None


def format_program(prog: PdsProgram) -> str:
    lines = []
    for name, bank in (("ds0", prog.ds0), ("ds1", prog.ds1)):
        if bank:
            lines.append(f"{name}: " + " ".join(f"{w:08x}" for w in bank))
    lines += [format_insn(i) for i in prog.code]
    return "\n".join(lines)


def format_insn(insn: PdsInsn) -> str:
    line = f"{insn.index:4x}: {insn.word:08x}  {insn.text}"
    if insn.unexplained:
        line += f"    ?? {insn.unexplained:#010x}"
    return line
