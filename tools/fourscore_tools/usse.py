"""usse instruction decoder and disassembler for the sgx535 shader engine.

the encoding follows the sgx545 description in reference/powervr_sgx-docs/ISA.md (mit licensed), which
says the usse1 cores share that instruction set. an instruction is 64 bits stored low word first; bit
names below use 0-63 with hN = 32 + N, as the reference does with l<n> / h<n>.

every form names the bits it reads. bits a form does not name are reported as unexplained, which is
how this decoder measures where the sgx535 departs from the sgx545 rather than hiding the gap.
"""

from __future__ import annotations

import re
import struct
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass

Range = tuple[int, int]

CLASS_NAMES = {
    0x00: "float3", 0x01: "fscalar", 0x02: "fdot", 0x03: "fminmax", 0x04: "fderiv", 0x05: "move",
    0x06: "fmad16", 0x07: "efo", 0x08: "pck", 0x09: "test", 0x0A: "and/or", 0x0B: "xor", 0x0C: "shl/rol",
    0x0D: "shr/asr", 0x0E: "rlp", 0x0F: "testmask", 0x10: "sop2", 0x11: "sop3", 0x12: "sopwm", 0x13: "ima8",
    0x14: "ima16", 0x15: "imae", 0x16: "op16", 0x17: "fir", 0x18: "dot", 0x19: "fpma", 0x1A: "ima32",
    0x1B: "fdual", 0x1C: "smp", 0x1D: "ld", 0x1E: "st", 0x1F: "special",
}

PRED3 = ["", "(p0) ", "(p1) ", "(p2) ", "(p3) ", "(!p0) ", "(!p1) ", "(pn) "]
PRED2 = ["", "(p0) ", "(p1) ", "(!p0) "]

# (bank, ext) -> operand kind per slot; "[]" is an indexed operand, "cg" the constant / special bank
DST_KINDS = {(0, 0): "r", (1, 0): "o", (2, 0): "pa", (3, 0): "[]",
             (0, 1): "sa", (1, 1): "g", (2, 1): "idx", (3, 1): "i"}
SRC_KINDS = {(0, 0): "r", (1, 0): "o", (2, 0): "pa", (3, 0): "sa",
             (0, 1): "[]", (1, 1): "cg", (2, 1): "#", (3, 1): "i"}
SRC0_KINDS = {(0, 0): "r", (1, 0): "pa", (0, 1): "o", (1, 1): "sa"}
INDEX_BANKS = ["r", "o", "pa", "sa"]
HALVED = ("r", "o", "pa", "sa")

FLOAT_SCALAR = ["frcp", "frsq", "flog2", "fexp2", "fsqrt", "fsin", "fcos"]
MOVC_TYPES = ["", "u8", "i16", "i32", "f32", "c10", "s6", "s7"]
MOVC_CONDS = ["z", "nz", "ltz", "gez"]
PCK_FORMATS = ["u8", "s8", "o8", "u16", "s16", "f16", "f32", "c10"]
TEST_ALU = {0x00: "fadd", 0x03: "fsubflr", 0x04: "frcp", 0x05: "frsq", 0x06: "flog2", 0x07: "fexp2",
            0x08: "fdp", 0x09: "fmin", 0x0A: "fmax", 0x0B: "fdsx", 0x0C: "fdsy", 0x0D: "fmul", 0x0E: "fsub",
            0x16: "iadd16", 0x17: "isub16", 0x18: "imul16", 0x19: "iaddu16", 0x1A: "isubu16",
            0x1B: "imulu16", 0x1C: "iadd32", 0x1D: "iaddu32", 0x27: "fpadd8", 0x28: "fpsub8",
            0x30: "and", 0x31: "or", 0x32: "xor", 0x33: "shl", 0x34: "shr", 0x35: "rol", 0x37: "asr",
            **{0x20 + n: f"i8op{n}" for n in range(7)}}
# (sign, zero, combine) -> condition name, from the reference's test table
TEST_CONDS = {(1, 2, 1): "lt", (1, 1, 0): "le", (0, 1, 1): "eq", (0, 2, 1): "ne", (2, 2, 1): "gt",
              (2, 1, 0): "ge", (1, 0, 1): "neg", (2, 0, 1): "pos"}
TESTMASK_TYPES = ["byte", "word", "dword", "tm3"]
FDUAL_PRI = ["fmad", "mov", "fadm", "fmsa", "fddp", "fminmax", "ima32", "fssq"]
FDUAL_SEC = ["fmad", "fmad16", "fmsa", "fsubflr", "fmaxmin", "frcp", "frsq", "fexp2", "flog2", "fsin",
             "fcos", "fadd", "fsub", "fmul", "ima32", "mov"]
FDUAL_SRC = ["i0", "i1", "i2", "s"]
FDUAL_MSRC = ["i0", "i1", "i2", "x3", "src0", "src1", "src2", "x7"]
LD_MODES = ["a", "l", "t", "am3"]
LD_SIZES = ["d", "w", "b", "q"]
SMP_DIMS = ["1d", "2d", "3d", "dim3"]
SMP_LODS = ["", ".bias", ".lod", ".grad"]

# per class control fields of the integer / fixed point group: name -> bit ranges (low bits first)
INT_FIELDS: dict[int, list[tuple[str, tuple[Range, ...]]]] = {
    0x10: [("c1", ((38, 40), (56, 56))), ("c2", ((35, 37), (47, 47))), ("cop", ((18, 19),)),
           ("cs1c", ((20, 20),)), ("a1", ((52, 53), (43, 43))), ("a2", ((41, 42), (34, 34))),
           ("aop", ((16, 17),)), ("as1c", ((15, 15),)), ("aneg", ((14, 14),))],
    0x11: [("c1", ((38, 40), (56, 56))), ("c2", ((35, 37), (47, 47))), ("f21", ((53, 53),)),
           ("f10", ((42, 42),)), ("f20", ((52, 52),)), ("f12", ((44, 46),)), ("f9", ((41, 41),)),
           ("f11", ((43, 43),))],
    0x12: [("mask", ((44, 44), (45, 45), (46, 46), (43, 43))), ("c1", ((38, 40), (56, 56))),
           ("c2", ((35, 37), (47, 47))), ("cop", ((52, 53),)), ("aop", ((41, 42),))],
    0x13: [("c0", ((52, 53), (42, 42))), ("c1", ((37, 37), (56, 56))), ("c2", ((36, 36), (47, 47))),
           ("a0", ((41, 41), (38, 38))), ("a1c", ((39, 39),)), ("a2c", ((40, 40),)), ("sat", ((43, 43),)),
           ("neg0", ((35, 35),))],
    0x14: [("sgn", ((43, 43),)), ("sat", ((42, 42),)), ("f2_15", ((35, 36),)), ("dflag1", ((56, 56),)),
           ("f1", ((38, 39),)), ("f2", ((40, 41),)), ("s1hi", ((52, 52),)), ("s2hi", ((37, 37),)),
           ("neg2", ((53, 53),))],
    0x15: [("sgn", ((43, 43),)), ("sat", ((42, 42),)), ("f2_15", ((35, 37),)), ("t2", ((38, 39),)),
           ("s0hi", ((56, 56),)), ("s1hi", ((53, 53),)), ("s2hi", ((52, 52),)), ("cout", ((40, 40),)),
           ("cin", ((41, 41),)), ("ci", ((47, 47),))],
    0x16: [("sub", ((52, 53),)), ("ctl", ((35, 43),)), ("f15", ((47, 47),)), ("f24", ((56, 56),))],
    0x17: [("firh", ((34, 34),)), ("ctl", ((35, 43),)), ("f14", ((46, 47),)), ("a8", ((52, 53),)),
           ("f24", ((56, 56),))],
    0x18: [("dot4", ((56, 56),)), ("f6", ((38, 38),)), ("cs", ((39, 40),)), ("s1c", ((43, 43),)),
           ("s2c", ((47, 47),)), ("f4", ((36, 36),)), ("a1", ((52, 53),)), ("a2", ((41, 42), (35, 35)))],
    0x19: [],
    0x1A: [("op1adrc", ((52, 52),)), ("sgn", ((41, 41),)), ("hi", ((36, 38),)), ("cin", ((42, 43),)),
           ("negp", ((40, 40),)), ("neg2", ((39, 39),))],
}
INT_FIELDS[0x19] = INT_FIELDS[0x13]
INT_NO_REPEAT = (0x11, 0x12)


class UsseError(ValueError):
    """raised for code that cannot be split into 64 bit instructions."""


@dataclass(frozen=True)
class Insn:
    """one decoded instruction; unexplained holds the set bits no field of the form names."""

    index: int
    lo: int
    hi: int
    opcode: int
    text: str
    unexplained: int
    end: bool
    target: int | None = None

    @property
    def word(self) -> int:
        return self.lo | self.hi << 32


def bit_names(mask: int) -> str:
    """names set bits the way the reference does: l0-l31 for the low word, h0-h31 for the high one."""
    return " ".join(f"l{n}" if n < 32 else f"h{n - 32}" for n in range(64) if mask >> n & 1)


class _Fields:
    """reads named bit ranges from one instruction and records which bits were read."""

    def __init__(self, lo: int, hi: int) -> None:
        self.v = lo | hi << 32
        self.used = 0

    def get(self, *ranges: Range) -> int:
        value = 0
        shift = 0
        for a, b in ranges:
            n = b - a + 1
            mask = (1 << n) - 1
            self.used |= mask << a
            value |= (self.v >> a & mask) << shift
            shift += n
        return value

    def h(self, a: int, b: int | None = None) -> int:
        return self.get((32 + a, 32 + (a if b is None else b)))

    def l(self, a: int, b: int | None = None) -> int:
        return self.get((a, a if b is None else b))

    def peek_h(self, a: int, b: int | None = None) -> int:
        """reads high word bits without marking them, for choosing a form before decoding it."""
        b = a if b is None else b
        return self.v >> (32 + a) & ((1 << (b - a + 1)) - 1)

    def unexplained(self) -> int:
        return self.v & ~self.used


def reg(kind: int | str, num: int, width: int = 7, flag: bool = False, flag_name: str = "f16") -> str:
    """formats one operand; width 6 is the format select / format control numbering."""
    k = str(kind)
    if k == "[]":
        bank = num >> (width - 2)
        idx = (num >> (width - 3) & 1) + 1
        off = num & ((1 << (width - 3)) - 1)
        text = f"{INDEX_BANKS[bank]}[idx{idx}+{off}]"
    elif k == "cg":
        text = f"c{num}" if num < 64 else f"g{num - 64}"
    elif k == "#":
        text = f"#{num}"
    elif flag and flag_name == "f16" and k in HALVED:
        return f"{k}{num >> 1}.f16.{'hi' if num & 1 else 'lo'}"
    else:
        text = f"{k}{num}"
    return text + (f".{flag_name}" if flag else "")


def _split(raw: int, fmt: bool, kind: str, width: int = 7) -> tuple[int, int, bool]:
    """applies format select: a 6 bit number plus a flag bit, except for kinds that keep 7 bits."""
    if fmt and kind not in ("cg", "idx"):
        return raw & 0x3F, 6, bool(raw >> 6 & 1)
    return raw, width, False


def op_dst(f: _Fields, ext: bool = True, fmt: bool = False) -> str:
    num = f.l(21, 27)
    bank = f.h(0, 1)
    e = f.h(19) if ext else 0
    kind = DST_KINDS[(bank, e)]
    n, w, flag = _split(num, fmt, kind)
    return reg(kind, n, w, flag)


def op_src(f: _Fields, slot: int, ext: bool = True, fmt: bool = False, flag_name: str = "f16") -> str:
    """slot 1: l7-13, bank l30-31, ext h17; slot 2: l0-6, bank l28-29, ext h16."""
    if slot == 1:
        num, bank, e = f.l(7, 13), f.l(30, 31), (f.h(17) if ext else 0)
    else:
        num, bank, e = f.l(0, 6), f.l(28, 29), (f.h(16) if ext else 0)
    kind = SRC_KINDS[(bank, e)]
    n, w, flag = _split(num, fmt, kind)
    return reg(kind, n, w, flag, flag_name)


def op_src0(f: _Fields, ext_bit: int | None = None, fmt: bool = False, flag_name: str = "f16") -> str:
    num = f.l(14, 20)
    bank = f.h(2)
    e = f.h(ext_bit) if ext_bit is not None else 0
    kind = SRC0_KINDS[(bank, e)]
    n, w, flag = _split(num, fmt, kind)
    return reg(kind, n, w, flag, flag_name)


def unused_src2(f: _Fields) -> str:
    """the vendor pattern for an unused src2 is #0 (bank 2 + ext); anything else is shown."""
    value = f.l(0, 6) | f.l(28, 29) << 7 | f.h(16) << 9
    return "" if value == 0x300 else f"unused2={value:#x}"


def _mods(f: _Fields, neg: int | None, ab: int | None, text: str) -> str:
    n = f.h(neg) if neg is not None else 0
    a = f.h(ab) if ab is not None else 0
    if a:
        text = f"|{text}|"
    return f"-{text}" if n else text


def _flags(f: _Fields, *names: tuple[str, int]) -> list[str]:
    return [name for name, b in names if f.h(b)]


def _fmt(pred: str, mnem: str, ops: Iterable[str], extra: Iterable[str]) -> str:
    ops_text = ", ".join(o for o in ops if o)
    extra_list = [e for e in extra if e]
    text = f"{pred}{mnem}" + (f" {ops_text}" if ops_text else "")
    return text + (f"  [{' '.join(extra_list)}]" if extra_list else "")


def _float_repeat(f: _Fields) -> list[str]:
    out: list[str] = []
    rpt = f.h(12, 13) + 1
    if f.h(21):
        out.append("moe")
    else:
        out += _flags(f, ("inc0", 15), ("inc1", 14), ("inc2", 8))
    if rpt > 1:
        out.append(f"rpt={rpt}")
    return out


def _rcnt(f: _Fields, default_mask: int) -> list[str]:
    value = f.h(12, 15)
    if f.h(21):
        return ["rcnt"] + ([f"rpt={value + 1}"] if value else [])
    return [] if value == default_mask else [f"mask={value}"]


def _alu_common(f: _Fields, nosched_bit: int = 11, end: bool = True) -> tuple[str, list[str]]:
    pred = PRED3[f.h(24, 26)]
    extra = _flags(f, ("skipinv", 23), ("syncs", 20), ("nosched", nosched_bit))
    if end:
        extra += _flags(f, ("end", 18))
    return pred, extra


def _dec_float(f: _Fields, op: int) -> str:
    pred, extra = _alu_common(f)
    if op == 0x01:
        sub = f.h(9, 10) | f.h(16) << 2
        mnem = FLOAT_SCALAR[sub] if sub < len(FLOAT_SCALAR) else f"fscalar{sub}"
        src = _mods(f, 5, 6, op_src(f, 1))
        extra += _flags(f, ("f16", 7), ("c10", 8), ("f16d", 2))
        chan = f.h(3, 4)
        if chan:
            extra.append(f"chan={chan}")
        extra += _rcnt(f, 0)
        return _fmt(pred, mnem, [op_dst(f), src], extra)
    if op == 0x06:
        ops = [op_dst(f), _mods(f, None, 7, op_src0(f)), _mods(f, 5, 6, op_src(f, 1)), _mods(f, 3, 4, op_src(f, 2))]
        names = ["", "ll", "hh", "f32"]
        for i, value in enumerate((f.h(9, 10), f.h(13) | f.h(18) << 1, f.h(21, 22))):
            if value:
                extra.append(f"swz{i}={names[value]}")
        extra = [e for e in extra if e != "end"]
        extra += _flags(f, ("inc0", 15), ("inc1", 14), ("inc2", 8))
        if f.h(12):
            extra.append("rpt=2")
        return _fmt(pred, "fmad16", ops, extra)
    fmt = bool(f.h(22))
    if fmt:
        extra.append("fmt")
    extra += _float_repeat(f)
    if op == 0x00:
        sub = f.h(9, 10)
        mnem = ["fmad", "fadm", "fmsa", "fsubflr"][sub]
        dst = op_dst(f)
        s1 = _mods(f, 5, 6, op_src(f, 1, fmt=fmt))
        s2 = _mods(f, 3, 4, op_src(f, 2, fmt=fmt))
        if sub == 3:
            return _fmt(pred, mnem, [dst, s1, s2], extra)
        s0 = _mods(f, None, 7, op_src0(f, fmt=fmt))
        return _fmt(pred, mnem, [dst, s0, s1, s2], extra)
    if op == 0x02:
        sub = f.h(9, 10)
        if sub == 0:
            dst = op_dst(f)
            if f.l(14):
                cp = f"cp{f.l(15, 17)}"
                return _fmt(pred, "fdpc", [dst, cp, _mods(f, 5, 6, op_src(f, 1, fmt=fmt)),
                                           _mods(f, 3, 4, op_src(f, 2, fmt=fmt))], extra)
            return _fmt(pred, "fdp", [dst, _mods(f, 5, 6, op_src(f, 1, fmt=fmt)),
                                      _mods(f, 3, 4, op_src(f, 2, fmt=fmt))], extra)
        dst = op_dst(f, ext=False)
        internal = f"i{f.h(19)}"
        s0 = op_src0(f, fmt=fmt)
        if sub == 1:
            return _fmt(pred, "fddp", [dst, internal, _mods(f, None, 7, s0), _mods(f, 5, 6, op_src(f, 1, fmt=fmt)),
                                       _mods(f, 3, 4, op_src(f, 2, fmt=fmt))], extra)
        cps = [f"cp{f.h(3, 5)}", f"cp{f.h(6, 8)}"]
        return _fmt(pred, "fddpc" if sub == 2 else "fdot3", [dst, internal, *cps, s0, op_src(f, 1, fmt=fmt),
                                                            op_src(f, 2, fmt=fmt)], extra)
    if op == 0x03:
        mnem = "fminmax" if f.h(9) else "fmaxmin"
        return _fmt(pred, mnem, [op_dst(f), _mods(f, None, 7, op_src0(f, fmt=fmt)),
                                 _mods(f, 5, 6, op_src(f, 1, fmt=fmt)), _mods(f, 3, 4, op_src(f, 2, fmt=fmt))], extra)
    mnem = "fdsy" if f.h(9) else "fdsx"
    return _fmt(pred, mnem, [op_dst(f), _mods(f, 5, 6, op_src(f, 1, fmt=fmt)),
                             _mods(f, 3, 4, op_src(f, 2, fmt=fmt))], extra)


def _dec_move(f: _Fields) -> str:
    pred, extra = _alu_common(f)
    form = f.h(8, 10)
    extra += _rcnt(f, 0)
    if form == 0:
        extra.append(unused_src2(f))
        return _fmt(pred, "mov", [op_dst(f), op_src(f, 1)], extra)
    cond = f.h(7) | f.h(22) << 1
    if form <= 5:
        return _fmt(pred, f"movc.{MOVC_CONDS[cond]}.{MOVC_TYPES[form]}",
                    [op_dst(f), op_src0(f), op_src(f, 1), op_src(f, 2)], extra)
    a3f = f.h(5, 6)
    extra += [f"f={cond}"] if cond else []
    extra += [f"a3f={a3f}"] if a3f else []
    ops = [op_dst(f)] + ([] if form == 6 else [op_src0(f)]) + [op_src(f, 1), op_src(f, 2)]
    return _fmt(pred, f"op0xf3.s{form}", ops, extra)


def _efo_src2(f: _Fields) -> str:
    num, bank, e = f.l(0, 6), f.l(28, 29), f.h(7)
    return reg(SRC_KINDS[(bank, e)], num)


def _dec_efo(f: _Fields) -> str:
    pred = PRED2[f.h(24, 25)]
    extra = _flags(f, ("skipinv", 23), ("nosched", 11))
    rpt = f.h(12, 13) + 1
    d = ["i0", "i1", "a0", "a1"][f.h(20, 21)]
    i = ["i0=a0,i1=a1", "i0=a1,i1=a0", "i0=m0,i1=m1", "i0=a0,i1=m1"][f.h(18, 19)]
    a = ["a0=m0+m1,a1=i1+i0", "a0=m0+s0,a1=i1+i0", "a0=m0+i0,a1=i1+m1", "a0=s0+s2,a1=s1+s2"][f.h(16, 17)]
    m = ["m0=s0*s2,m1=s1*s2", "m0=s2*s1,m1=s2*s2", "m0=s1*s0,m1=s2*s2", "m0=s1*i0,m1=s2*i1"][f.h(14, 15)]
    extra += [f"d={d}", f"i={i}", f"a={a}", f"m={m}"]
    extra += _flags(f, ("wi0", 10), ("wi1", 9), ("a0rneg", 26), ("a0lneg", 22), ("f3_10", 8))
    if rpt > 1:
        extra.append(f"rpt={rpt}")
    ops = [op_dst(f, ext=False), _mods(f, 5, None, op_src0(f, ext_bit=6)),
           _mods(f, 4, None, op_src(f, 1, ext=False)), _mods(f, 3, None, _efo_src2(f))]
    return _fmt(pred, "efo", ops, extra)


def _dec_pck(f: _Fields) -> str:
    pred, extra = _alu_common(f, nosched_bit=22)
    src_fmt, dst_fmt = PCK_FORMATS[f.h(9, 11)], PCK_FORMATS[f.h(6, 8)]
    dmask = f.h(2, 5)
    if dmask != 15:
        extra.append(f"dmask={dmask}")
    floats = src_fmt in ("f16", "f32") and dst_fmt in ("f16", "f32")
    if f.l(18):
        extra.append("rint" if floats else "scale")
    rnd = f.l(19, 20)
    if rnd:
        extra.append(f"rnd={rnd}")
    extra += _rcnt(f, 1)
    lane1, lane2 = f.l(16, 17), f.l(14, 15)
    s1 = op_src(f, 1) + (f".l{lane1}" if lane1 else "")
    s2 = op_src(f, 2) + (f".l{lane2}" if lane2 else "")
    return _fmt(pred, f"pck.{dst_fmt}.{src_fmt}", [op_dst(f), s1, s2], extra)


def _dec_test(f: _Fields, op: int) -> str:
    pred, extra = _alu_common(f, nosched_bit=22, end=False)
    alu = f.l(14, 19)
    alu_name = TEST_ALU.get(alu, f"alu{alu:02x}")
    sign, zero, comb = f.h(10, 11), f.h(8, 9), f.h(7)
    cond = TEST_CONDS.get((sign, zero, comb), f"s{sign}z{zero}{'a' if comb else 'o'}")
    fmt = bool(f.h(18))
    if fmt:
        extra.append("fmt")
    extra += _flags(f, ("f2_0", 21))
    mask = f.h(12, 15)
    has_dst = f.l(20)
    if has_dst:
        dst = op_dst(f, fmt=fmt)
    else:
        raw = f.l(21, 27) | f.h(0, 1) << 7 | f.h(19) << 9
        dst = ""
        if raw != 0x280:
            extra.append(f"nodst={raw:#x}")
    s1, s2 = op_src(f, 1, fmt=fmt), op_src(f, 2, fmt=fmt)
    if op == 0x09:
        chan = f.h(4, 6)
        if chan:
            extra.append(f"chan={chan}")
        if mask != 1:
            extra.append(f"mask={mask}")
        return _fmt(pred, f"test.{alu_name}.{cond}", [f"p{f.h(2, 3)}", dst, s1, s2], extra)
    if mask != 1:
        extra.append(f"mask={mask}")
    return _fmt(pred, f"testmask.{alu_name}.{cond}.{TESTMASK_TYPES[f.h(4, 5)]}", [dst, s1, s2], extra)


def _dec_bitwise(f: _Fields, op: int) -> str:
    pred, extra = _alu_common(f, nosched_bit=22)
    extra += _rcnt(f, 1)
    if op == 0x0E:
        extra.append(unused_src2(f))
        return _fmt(pred, "rlp", [op_dst(f), op_src(f, 1), f"p{f.l(14, 15)}"], extra)
    sub = f.h(3)
    mnem = {0x0A: ["and", "or"], 0x0B: ["xor", "xor.s1"], 0x0C: ["shl", "rol"], 0x0D: ["shr", "asr"]}[op][sub]
    if f.h(11):
        mnem += ".inv"
    extra += _flags(f, ("partial", 2))
    rot = f.h(6, 10)
    if rot:
        extra.append(f"rot={rot}")
    dst, s1 = op_dst(f), op_src(f, 1)
    if f.l(28, 29) == 2 and f.h(16):
        value = f.l(0, 6) | f.l(14, 20) << 7 | f.h(4, 5) << 14
        s2 = f"#{value:#x}"
    else:
        s2 = op_src(f, 2)
    return _fmt(pred, mnem, [dst, s1, s2], extra)


def _dec_int(f: _Fields, op: int) -> str:
    pred = PRED2[f.h(25, 26)]
    extra = _flags(f, ("skipinv", 23), ("nosched", 22), ("end", 18))
    if op not in INT_NO_REPEAT:
        rpt = f.h(12, 14) + 1
        if rpt > 1:
            extra.append(f"rpt={rpt}")
    for name, ranges in INT_FIELDS[op]:
        value = f.get(*ranges)
        if value:
            extra.append(f"{name}={value}")
    mnem = CLASS_NAMES[op]
    ops = [op_dst(f)]
    if op == 0x18:
        # dot: h5 set means a coissued src0 in l14-20; clear means those bits hold the alpha op controls
        if f.h(5):
            ops.append(op_src0(f))
        else:
            alpha_scale, s1ac, a1hi = f.l(16, 17), f.l(15), f.h(2)
            extra += [f"as={alpha_scale}"] if alpha_scale else []
            extra += ["s1ac"] if s1ac else []
            extra += ["a1hi"] if a1hi else []
    elif op == 0x1A:
        ops.append(op_src0(f, ext_bit=15))
    elif op not in (0x10, 0x12):
        ops.append(op_src0(f))
    ops += [op_src(f, 1), op_src(f, 2)]
    return _fmt(pred, mnem, ops, extra)


def _dec_fdual(f: _Fields) -> str:
    pred = PRED2[f.h(24, 25)]
    extra = _flags(f, ("skipinv", 23), ("nosched", 11), ("syncs", 20))
    pri = FDUAL_PRI[f.get((50, 50), (51, 51), (58, 58))]
    sec_n = f.h(6, 9)
    sec = FDUAL_SEC[sec_n]
    sd = ["i0", "i1", "i2", "i0s0"][f.get((37, 37), (45, 45))]
    extra.append(f"sd={sd}")
    if sec == "mov":
        extra.append(f"msrc={FDUAL_MSRC[f.get((46, 46), (47, 47), (53, 53))]}")
    else:
        sb, sc = f.h(14, 15), f.get((42, 42), (53, 53))
        extra += [f"sb={['i0', 'i1', 'i2', 'src1'][sb]}", f"sc={['i0', 'i1', 'i2', 'src2'][sc]}"]
    fmt = bool(f.h(22))
    if fmt:
        extra.append("fmt")
    if f.h(12):
        extra.append("rpt=2")
    s1 = ("-" if f.h(4) else "") + op_src(f, 1, fmt=fmt)
    s2 = ("-" if f.h(3) else "") + op_src(f, 2, fmt=fmt)
    return _fmt(pred, f"fdual.{pri}.{sec}", [op_dst(f, ext=False), op_src0(f, fmt=fmt), s1, s2], extra)


def _mem_bank(f: _Fields) -> str:
    return ["r", "pa", "o", "sa"][f.h(2) | f.h(18) << 1]


def _dec_smp(f: _Fields) -> str:
    pred = PRED3[f.h(24, 26)]
    extra = _flags(f, ("skipinv", 23), ("nosched", 22), ("syncs", 20))
    dim = SMP_DIMS[f.h(10, 11)]
    lod = f.h(8, 9)
    suffix = f".{dim}" + (".rdata" if f.peek_h(14) else "") + (".rinfo" if f.peek_h(15) else "")
    suffix += ".pcf" if f.h(5) else ""
    suffix += ".pcf16" if f.h(6) else ""
    suffix += ".f16" if f.h(3) else ""
    suffix += ".c10" if f.h(4) else ""
    suffix += SMP_LODS[lod]
    extra += _rcnt(f, 1)
    drc = f.h(0)
    if drc:
        extra.append(f"drc={drc}")
    dst = f"{'pa' if f.h(7) else 'r'}{f.l(21, 27)}"
    coord = f"{_mem_bank(f)}{f.l(14, 20)}"
    ops = [dst, coord, op_src(f, 1)]
    if lod:
        ops.append(op_src(f, 2))
    else:
        extra.append(unused_src2(f))
    return _fmt(pred, f"smp{suffix}", ops, extra)


def _dec_ld(f: _Fields, store: bool) -> str:
    pred = PRED3[f.h(24, 26)]
    if not store and f.peek_h(22):
        f.h(22)
        extra = _flags(f, ("skipinv", 23), ("syncs", 20), ("f2_3", 21), ("f2_2", 1))
        rpt = f.h(12, 15) + 1
        if rpt > 1:
            extra.append(f"rpt={rpt}")
        imm = f.get((37, 43), (48, 51))
        drc = f.h(0)
        if drc:
            extra.append(f"drc={drc}")
        dst = f"{'pa' if f.h(4) else 'r'}{f.l(21, 27)}"
        s0 = f"{'pa' if f.h(2) else 'r'}{f.l(14, 20)}"
        s1 = reg(SRC_KINDS[(f.l(30, 31), 0)], f.l(7, 13))
        s2 = reg(SRC_KINDS[(f.l(28, 29), 0)], f.l(0, 6))
        return _fmt(pred, f"eld.{'q' if f.h(3) else 'd'}", [dst, s1, s0, f"#{imm}", s2], extra)
    extra = _flags(f, ("skipinv", 23), ("syncs", 20), ("f2_3", 19), ("f2_9", 3), ("f2_2", 1), ("preinc", 8),
                   ("postinc", 9))
    if store:
        extra += _flags(f, ("nosched", 22))
    else:
        f.h(22)
    if f.h(21):
        extra.append("moe")
    rpt = f.h(12, 15) + 1
    if rpt > 1:
        extra.append(f"rpt={rpt}")
    mode, size = LD_MODES[f.h(10, 11)], LD_SIZES[f.h(4, 5)]
    rng = f.h(6)
    base = f"{_mem_bank(f)}{f.l(14, 20)}"
    off = op_src(f, 1)
    if store:
        extra += ["range"] if rng else []
        extra += [f"f3_13"] if f.h(0) else []
        f.h(7)
        return _fmt(pred, f"st.{mode}.{size}", [base, off, op_src(f, 2)], extra)
    drc = f.h(0)
    if drc:
        extra.append(f"drc={drc}")
    dst = f"{'pa' if f.h(7) else 'r'}{f.l(21, 27)}"
    ops = [dst, base, off]
    if rng:
        extra.append("range")
        ops.append(op_src(f, 2))
    else:
        extra.append(unused_src2(f))
    return _fmt(pred, f"ld.{mode}.{size}", ops, extra)


def _signed(value: int, bits: int) -> int:
    return value - (1 << bits) if value >> (bits - 1) & 1 else value


def _dec_special(f: _Fields, index: int) -> tuple[str, int | None]:
    group = f.peek_h(20, 22)
    if group == 0:
        f.h(20, 22)
        pred = PRED3[f.h(24, 26)]
        op = f.h(6, 8)
        extra = _flags(f, ("syncend", 23), ("xsyncend", 12), ("nosched", 11))
        if op in (0, 1):
            if op == 0 and f.peek_h(19):
                f.h(19)
                f.h(9)
                return _fmt(pred, "op0x98", [], extra), None
            f.h(19)
            extra += _flags(f, ("link", 9), ("f1_22", 10))
            raw = f.l(0, 17)
            if op == 0:
                return _fmt(pred, "ba", [f"#{raw:#x}"], extra), raw
            target = index + _signed(raw, 18)
            return _fmt(pred, "br", [f"#{_signed(raw, 18)}"], extra + [f"-> {target:#x}"]), target
        if op == 2:
            return _fmt(pred, "lapc", [], extra), None
        if op == 3:
            return _fmt(pred, "setl", [op_src(f, 1)], extra), None
        if op == 4:
            return _fmt(pred, "savl", [reg(DST_KINDS[(f.h(0, 1), 0)], f.l(21, 27))], extra), None
        if op == 5:
            extra += _flags(f, ("end", 18))
            extra += ["f2_26"] if f.l(0) else []
            extra += ["f3_5"] if f.l(1) else []
            return _fmt(pred, "nop", [], extra), None
        return _fmt(pred, f"flow{op}", [], extra), None
    if group == 1:
        f.h(20, 22)
        op = f.h(24, 26)
        extra = _flags(f, ("nosched", 18))
        if op <= 3 and f.peek_h(19):
            f.h(19)
            name = ["smoa", "smr", "smlsi", "smbo"][op]
            return _fmt("", f"{name}.r", [op_src(f, 1), op_src(f, 2)], extra), None
        if op == 0:
            vals = [_signed(f.get((30, 31), (32, 39)), 10), _signed(f.l(20, 29), 10), _signed(f.l(10, 19), 10),
                    _signed(f.l(0, 9), 10)]
            for i, rng in enumerate(((46, 47), (44, 45), (42, 43), (40, 41))):
                am = f.get(rng)
                if am:
                    extra.append(f"am{i}={am}")
            return _fmt("", "smoa", [f"#{v}" for v in vals], extra), None
        if op in (1, 3, 4):
            fields = [f.h(4, 15), f.get((24, 31), (32, 35)), f.l(12, 23), f.l(0, 11)]
            vals = [_signed(v, 12) if op == 4 else v for v in fields]
            return _fmt("", ["", "smr", "", "smbo", "imo"][op], [f"#{v}" for v in vals], extra), None
        if op == 2:
            ops = []
            for i, (lo_bit, flag_bit) in enumerate(((24, 3), (16, 2), (8, 1), (0, 0))):
                value = f.l(lo_bit, lo_bit + 7)
                if f.h(flag_bit):
                    ops.append("#0." + "".join("xyzw"[value >> (2 * k) & 3] for k in range(4)))
                else:
                    ops.append(f"#{_signed(value, 8)}")
            for name, a, b in (("lim0", 12, 15), ("lim1", 8, 11), ("lim2", 4, 7)):
                v = f.h(a, b)
                if v:
                    extra.append(f"{name}={v}")
            return _fmt("", "smlsi", ops, extra), None
        if op == 5:
            return _fmt("", "setfc", [f"#{f.l(0)}", f"#{f.l(8)}"], extra), None
        if op == 6:
            extra += _flags(f, ("skipinv", 23))
            return _fmt("", "op0xfd", [op_dst(f), f"#{f.h(11, 14)}"], extra), None
        return _fmt("", f"moe{op}", [], extra), None
    if group & 3 == 2:
        f.h(20, 21)
        op = f.h(24, 26)
        if op == 4:
            pred = PRED3[f.h(9, 11)]
            extra = _flags(f, ("skipinv", 23), ("nosched", 22), ("end", 18))
            imm = f.l(0, 20) | f.h(4, 8) << 21 | f.h(12, 17) << 26
            return _fmt(pred, "limm", [op_dst(f), f"#{imm:#x}"], extra), None
        extra = _flags(f, ("nosched", 11))
        if op in (0, 1):
            drc = f.h(0)
            extra += [f"drc={drc}"] if drc else []
            if op == 0:
                extra += _flags(f, ("path", 14))
            extra += _flags(f, ("skipinv", 23))
            return _fmt("", ["idf", "wdf"][op], [], extra), None
        if op == 2:
            return _fmt("", "op0xd7", [f"#{f.l(0, 3)}"], extra), None
        if op == 3:
            tgt = f.h(14, 15)
            extra += _flags(f, ("f12", 12), ("f13", 13), ("f10", 10), ("end", 18), ("skipinv", 23))
            extra += ["f3_20"] if f.l(21) else []
            n = f.get((32, 33), (41, 41))
            imm = f.l(22, 27) | f.h(3, 8) << 6 | f.h(22, 23) << 12
            extra += [f"n={n}"] if n else []
            extra += [f"imm={imm:#x}"] if imm else []
            return _fmt("", f"emit.t{tgt}", [op_src0(f, ext_bit=19), op_src(f, 1), op_src(f, 2)], extra), None
        if op == 5:
            return _fmt("", "release" if f.l(0) else "lock", [f"#{f.l(4, 6)}"], extra), None
        if op == 6:
            extra += _flags(f, ("skipinv", 23))
            if f.h(19):
                addr = f.l(0, 6) | f.l(14, 20) << 7 if f.l(28, 29) == 2 and f.h(16) else None
                src2 = f"#{addr:#x}" if addr is not None else op_src(f, 2)
                return _fmt("", "str", [src2, op_src(f, 1)], extra), None
            drc = f.h(0)
            extra += [f"drc={drc}"] if drc else []
            reg_off = f.l(0, 6) | f.l(14, 20) << 7 if f.l(28, 29) == 2 and f.h(16) else None
            addr_text = f"#{reg_off:#x}" if reg_off is not None else op_src(f, 2)
            return _fmt("", "ldr", [f"{'pa' if f.h(7) else 'r'}{f.l(21, 27)}", addr_text], extra), None
        extra += ["f3_6"] if f.l(3) else []
        return _fmt("", "op0xd6", [f"#{f.l(0, 2)}"], extra), None
    if group & 3 == 3:
        f.h(20, 21)
        op = f.h(24, 26)
        extra = _flags(f, ("end", 18), ("nosched", 11), ("syncs", 23), ("sel34", 5), ("sel36", 3), ("sel37", 4))
        srcs = [op_src0(f, ext_bit=19), op_src(f, 1), op_src(f, 2)]
        if op == 0:
            if f.h(15):
                return _fmt("", "ptoff", [], extra), None
            return _fmt("", "pcoeff", srcs, extra), None
        if op == 1:
            pred = PRED2[f.h(9, 10)]
            pd = f"p{f.h(7, 8)}" + ("" if f.h(6) else ".nw")
            extra += _flags(f, ("f2_25", 22))
            dst = reg(DST_KINDS[(f.h(0, 1), 0)], f.l(21, 27))
            return _fmt(pred, "atst8", [dst, pd, *srcs], extra), None
        if op == 3:
            return _fmt(PRED2[f.h(9, 10)], "depthf", srcs, extra), None
        return _fmt("", f"vis{op}", srcs, extra), None
    f.h(20, 22)
    op = f.h(24, 26)
    extra = _flags(f, ("nosched", 11))
    if op == 2:
        if f.h(18):
            pc, temps = f.l(0, 17), f.h(0, 7)
            extra += _flags(f, ("sel43", 13), ("end", 19))
            rate, wait = f.h(11, 12), f.h(8, 10)
            extra += [f"rate={rate}"] if rate else []
            extra += [f"wait={wait}"] if wait else []
            return _fmt("", "phas.i", [f"#{pc:#x}", f"#{temps}"], extra), pc
        extra += _flags(f, ("end", 19))
        return _fmt("", "phas", [op_src(f, 1), op_src(f, 2)], extra), None
    if op == 0:
        kind = f.h(12, 13)
        extra += _flags(f, ("f3_11", 15), ("f3_12", 14))
        return _fmt("", {1: "op0xff", 2: "op0xfe", 3: "op0x100"}.get(kind, "op0xfx"),
                    [op_src(f, 1), op_src(f, 2), f"#{f.h(8, 9)}"], extra), None
    return _fmt("", f"phase{op}", [], extra), None


def decode(lo: int, hi: int, index: int = 0) -> Insn:
    """decodes one instruction; index is its position from the code base, for branch targets."""
    f = _Fields(lo, hi)
    op = f.h(27, 31)
    target: int | None = None
    if op in (0x00, 0x01, 0x02, 0x03, 0x04, 0x06):
        text = _dec_float(f, op)
    elif op == 0x05:
        text = _dec_move(f)
    elif op == 0x07:
        text = _dec_efo(f)
    elif op == 0x08:
        text = _dec_pck(f)
    elif op in (0x09, 0x0F):
        text = _dec_test(f, op)
    elif 0x0A <= op <= 0x0E:
        text = _dec_bitwise(f, op)
    elif 0x10 <= op <= 0x1A:
        text = _dec_int(f, op)
    elif op == 0x1B:
        text = _dec_fdual(f)
    elif op == 0x1C:
        text = _dec_smp(f)
    elif op in (0x1D, 0x1E):
        text = _dec_ld(f, op == 0x1E)
    else:
        text, target = _dec_special(f, index)
    end = "end" in text.split("[")[-1].rstrip("]").split() if "[" in text else False
    return Insn(index, lo, hi, op, text, f.unexplained(), end, target)


def decode_program(code: bytes, first_index: int = 0) -> list[Insn]:
    """decodes consecutive 64 bit instructions; first_index numbers the first one from its code base."""
    if len(code) % 8:
        raise UsseError(f"code length {len(code)} is not a multiple of 8")
    pairs = struct.iter_unpack("<II", code)
    return [decode(lo, hi, first_index + i) for i, (lo, hi) in enumerate(pairs)]


_LIMM = re.compile(r"limm (\S+), #(0x[0-9a-f]+|\d+)")


def limm(insn: Insn) -> tuple[str, int] | None:
    """the destination and value of an unpredicated limm, the way end of tile programs load pbe state."""
    m = _LIMM.match(insn.text)
    return (m.group(1), int(m.group(2), 0)) if m else None


def format_insn(insn: Insn, show_words: bool = True) -> str:
    words = f"{insn.lo:08x} {insn.hi:08x}  " if show_words else ""
    line = f"{insn.index:5x}: {words}{insn.text}"
    if insn.unexplained:
        line += f"    ?? {bit_names(insn.unexplained)}"
    return line


@dataclass
class Stats:
    """per class counts and the unexplained bits seen in each, for comparing against the sgx545."""

    count: Counter[int]
    with_unexplained: Counter[int]
    bits: dict[int, Counter[int]]

    @classmethod
    def collect(cls, insns: Iterable[Insn]) -> Stats:
        count: Counter[int] = Counter()
        bad: Counter[int] = Counter()
        bits: dict[int, Counter[int]] = {}
        for insn in insns:
            count[insn.opcode] += 1
            if insn.unexplained:
                bad[insn.opcode] += 1
                per = bits.setdefault(insn.opcode, Counter())
                for n in range(64):
                    if insn.unexplained >> n & 1:
                        per[n] += 1
        return cls(count, bad, bits)

    def format(self) -> str:
        total = sum(self.count.values())
        clean = total - sum(self.with_unexplained.values())
        lines = [f"{total} instructions, {clean} fully explained ({100 * clean / max(total, 1):.1f}%)"]
        for op in sorted(self.count):
            line = f"  {op:02x} {CLASS_NAMES[op]:<9} {self.count[op]:6d}"
            if self.with_unexplained[op]:
                top = ", ".join(f"{bit_names(1 << n)} x{c}" for n, c in self.bits[op].most_common(6))
                line += f"  unexplained {self.with_unexplained[op]}: {top}"
            lines.append(line)
        return "\n".join(lines)


def disassemble(code: bytes, first_index: int = 0, show_words: bool = True,
                label: Callable[[int], str | None] | None = None) -> str:
    """listing of a code blob; label(index) may name instructions (for example branch targets)."""
    insns = decode_program(code, first_index)
    targets = {i.target for i in insns if i.target is not None}
    out: list[str] = []
    for insn in insns:
        name = label(insn.index) if label else None
        if name or insn.index in targets:
            out.append(f"{name or f'L{insn.index:x}'}:")
        out.append(format_insn(insn, show_words))
    return "\n".join(out)
