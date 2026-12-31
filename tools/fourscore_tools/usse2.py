"""disassembler for usse2, the shader instruction set of the sgx543 (iphone 5).

the bit layouts are the ones vita3k documents for the same core in the ps vita (reference/vita3k,
usse_translator_entry.cpp, gpl-2.0-or-later); emit is not in that table and follows the sgx545 notes and the
captured end of tile programs. qemu/hw/arm/s5l8930/sgx/usse2-*.c executes the same layouts. an instruction is
written as its name, its operands and then every other field that is not zero, so nothing is hidden.
"""

from __future__ import annotations

import struct
from collections.abc import Iterator
from dataclasses import dataclass

# bits from 63 down to 0: 0 and 1 are fixed, '-' is unknown, a letter is part of the field FIELDS names
PATTERNS: tuple[tuple[str, str, str], ...] = (
    ("vmad2", "00000dpps-ry-cbawwwineeeemmookttffgghhhhhhzzjjllllllqqqqqquuuuuu",
     "d=f16 p=pred s=skipinv r=sw0hi y=sync c=abs0 b=ext1 a=ext2 w=sw2 i=sw1hi n=nosched e=mask m=mod1 o=mod2 "
     "k=bank0 t=bankd f=bank1 g=bank2 h=dst z=sw1lo j=sw0lo l=src0 q=src1 u=src2"),
    ("vnmad32", "00001pppsrrydcbawwwwneeeemmoiittkkllffffffzzzzzzzggghhhhhhjjjjjj",
     "p=pred s=skipinv r=sw1c y=sync d=extd c=sw1b b=ext1 a=ext2 w=sw2 n=nosched e=mask m=mod1 o=mod2 i=sw1a "
     "t=bankd k=bank1 l=bank2 f=dst z=sw1 g=op h=src1 j=src2"),
    ("vnmad16", "00010pppsrrydcbawwwwneeeemmoiittkkllffffffzzzzzzzggghhhhhhjjjjjj",
     "p=pred s=skipinv r=sw1c y=sync d=extd c=sw1b b=ext1 a=ext2 w=sw2 n=nosched e=mask m=mod1 o=mod2 i=sw1a "
     "t=bankd k=bank1 l=bank2 f=dst z=sw1 g=op h=src1 j=src2"),
    ("vmad", "00011pppsg1oderaaittnwwwwcbfhzkkjjllmmmmmmqqqquuuuvvxyAAAABBBBBB",
     "p=pred s=skipinv g=swg1ext o=vec4 d=extd e=end r=ext1 a=rmode i=absg0 t=rpt n=nosched w=mask c=neg1 b=abs1 "
     "f=negg1 h=absg1 z=swg0ext k=bankd j=bank1 l=g0 m=dst q=swg0 u=swg1 v=g1 x=negg0 y=sw1ext A=sw1 B=src1"),
    ("vdp", "00011pppsc0oderaagttnwwwwbflllkkhhiijjjjjjzzzzmmmqqqyyyxxxuuuuuu",
     "p=pred s=skipinv c=clip o=vec4 d=extd e=end r=ext1 a=rmode g=absg0 t=rpt n=nosched w=mask b=neg1 f=abs1 "
     "l=plane k=bankd h=bank1 i=g0 j=dst z=swg0 m=sw1w q=sw1z y=sw1y x=sw1x u=src1"),
    ("vdual", "0010cgsskdtpuuuunaaalriiiiwwwwmmffeebbbbbbbooohhjqvvxxyyyzzzzzzz",
     "c=vec4 g=negg1 s=pred k=skipinv d=op1ext t=f16 p=swg1ext u=swu n=negu a=op1 l=op2ext r=op1unified i=swg0 "
     "w=swg1 m=bankd f=banku e=gdst b=dst o=op2 h=srccfg j=g2hi q=g2lo v=g1 x=g0 y=mask z=srcu"),
    ("vcomp", "00110pppsddyenr-aaaaobbccmmff-ttkk--ggggggg-------hhhhhhh---wwww",
     "p=pred s=skipinv d=dfmt y=sync e=extd n=end r=ext1 a=rpt o=nosched b=op c=sfmt m=mod1 f=comp t=bankd "
     "k=bank1 g=dst h=src1 w=mask"),
    ("vmov", "00111pppstrydecbmmaanoooiwwwwkllffgghhhhjjjjjjqqqqqquuuuuuvvvvvv",
     "p=pred s=skipinv t=testhi r=sw0sel y=sync d=extd e=end c=ext1 b=ext2 m=kind a=rpt n=nosched o=fmt "
     "i=testlo w=sw k=bank0 l=bankd f=bank1 g=bank2 h=mask j=dst q=src0 u=src1 v=src2"),
    ("vpck", "01000pppsnuydercaaaaffftttmmmmbbkkllgggggggoohiijjqqqqqqvwwwwwwx",
     "p=pred s=skipinv n=nosched u=unknown y=sync d=extd e=end r=ext1 c=ext2 a=rpt f=sfmt t=dfmt m=mask b=bankd "
     "k=bank1 l=bank2 g=dst o=c3 h=scale i=c1 j=c2 q=src1 v=c0hi w=src2 x=c0lo"),
    ("vtst", "01001ppps-oydrceavttiizzmhhhnnbbkkffgggggggwlluuuujjjjjjjqqqqqqq",
     "p=pred s=skipinv o=once y=sync d=extd r=neg1 c=ext1 e=ext2 a=f32 v=scalar2 t=rpt i=sign z=zero m=and h=chan "
     "n=pdst b=bankd k=bank1 f=bank2 g=dst w=wben l=sel u=op j=src1 q=src2"),
    ("vtstmsk", "01111ppps-oydtrcevuuiizzm-aa--bbnnkkfffffffwllgggghhhhhhhjjjjjjj",
     "p=pred s=skipinv o=once y=sync d=extd t=neg1 r=ext1 c=ext2 e=f32 v=scalar2 u=rpt i=sign z=zero m=and "
     "a=mtype b=bankd n=bank1 k=bank2 f=dst w=wben l=sel g=op h=src1 j=src2"),
    ("vbw", "01ooopppsnrydecxaaaaittttthhbwkkffggjjjjjjjlllllllmmmmmmmqqqqqqq",
     "o=op1 p=pred s=skipinv n=nosched r=rsel y=sync d=extd e=end c=ext1 x=ext2 a=rpt i=inv2 t=rot2 h=immhi b=op2 "
     "w=half k=bankd f=bank1 g=bank2 j=dst l=immmid m=src1 q=src2"),
    ("sop2", "10000ppcsnaaderbmooofllggghhhittkkjjqqqqqqquvvwwxyzzzzzzzAAAAAAA",
     "p=pred c=cmod1 s=skipinv n=nosched a=asel1 d=extd e=end r=ext1 b=ext2 m=cmod2 o=rpt f=amod1 l=asel2 g=csel1 "
     "h=csel2 i=amod2 t=bankd k=bank1 j=bank2 q=dst u=comp1 v=cop w=aop x=acomp1 y=dmod z=src1 A=src2"),
    ("sop2m", "10010ppmsnccderbowwwwaalllfff-ttkkgguuuuuuu-------hhhhhhhiiiiiii",
     "p=pred m=mod1 s=skipinv n=nosched c=cop d=extd e=end r=ext1 b=ext2 o=mod2 w=mask a=aop l=sel1 f=sel2 t=bankd "
     "k=bank1 g=bank2 u=dst h=src1 i=src2"),
    ("sop3", "10001ppcsnooderbmallfgghhhiiikttjjqquuuuuuuvvvvvvvwwwwwwwxxxxxxx",
     "p=pred c=cmod1 s=skipinv n=nosched o=cop d=extd e=end r=ext1 b=ext2 m=cmod2 a=amod1 l=asel1 f=dmod g=aop "
     "h=csel1 i=csel2 k=bank0 t=bankd j=bank1 q=bank2 u=dst v=src0 w=src1 x=src2"),
    ("i8mad", "10011ppcsneedarbmtttuolfghijkqvvwwxxyyyyyyyzzzzzzzAAAAAAABBBBBBB",
     "p=pred c=cmod1 s=skipinv n=nosched e=csel0 d=extd a=end r=ext1 b=ext2 m=cmod2 t=rpt u=sat o=cmod0 l=asel0 "
     "f=amod2 g=amod1 h=amod0 i=csel1 j=csel2 k=neg0 q=bank0 v=bankd w=bank1 x=bank2 y=dst z=src0 A=src1 B=src2"),
    ("i16mad", "10100ppasnredbck-tttmmffoolhhgiijjqquuuuuuuvvvvvvvwwwwwwwxxxxxxx",
     "p=pred a=abs s=skipinv n=nosched r=neg2 e=hi1 d=extd b=end c=ext1 k=ext2 t=rpt m=mode f=fmt2 o=fmt1 l=hi2 "
     "h=orshift g=bank0 i=bankd j=bank1 q=bank2 u=dst v=src0 w=src1 x=src2"),
    ("i32mad", "10101pps-nrcdeba0tttif00yy000kgghhjjlllllllmmmmmmmoooooooqqqqqqq",
     "p=pred s=hi0 n=nosched r=hi1 c=hi2 d=extd e=end b=ext1 a=ext2 t=rpt i=signed f=sat y=fmt2 k=bank0 g=bankd "
     "h=bank1 j=bank2 l=dst m=src0 o=src1 q=src2"),
    ("i32mad2", "11010ppp-nssdercbooo00iga0000kttffhhjjjjjjjlllllllmmmmmmmqqqqqqq",
     "p=pred n=nosched s=sn d=extd e=end r=ext1 c=ext2 b=ext0 o=rpt i=signed g=neg1 a=neg2 k=bank0 t=bankd f=bank1 "
     "h=bank2 j=dst l=src0 m=src1 q=src2"),
    ("smp", "11100pppsn-ymrceffaaddlltbbggkhhiijjoooooooqqqqqqquuuuuuuvvvvvvv",
     "p=pred s=skipinv n=nosched y=sync m=minpack r=ext0 c=ext1 e=ext2 f=fconv a=count d=dim l=lod t=pa b=sbmode "
     "g=fmt0 k=bank0 h=drc i=bank1 j=bank2 o=dst q=src0 u=src1 v=src2"),
    ("phas", "11111010s100eirc--matwwwppppppppbbnn--------xxxxxxoooooooddddddd",
     "s=sprvv e=end i=imm r=ext1 c=ext2 m=mode a=ratehi t=ratelo w=wait p=temps b=bank1 n=bank2 x=pchi o=pcmid "
     "d=pclo"),
    ("nop", "11111----000-e---------101--------------------------------------", "e=end"),
    ("br", "11111ppps000e-----wynba00r----------------iloooooooooooooooooooo",
     "p=pred s=syncend e=exception w=pwait y=sync n=nosched b=monitor a=link r=rel i=any l=all o=off"),
    ("smlsi", "11111010--01-n--ttttppppssssdrcieeeeeeeeaaaaaaaabbbbbbbbffffffff",
     "n=nosched t=temps p=pas s=sas d=swd r=sw0 c=sw1 i=sw2 e=incd a=inc0 b=inc1 f=inc2"),
    ("smbo", "11111011--01-n--ddddddddddddssssssssssssrrrrrrrrrrrrcccccccccccc",
     "n=nosched d=offd s=off0 r=off1 c=off2"),
    ("kill", "11111001--11000000000pp0000001101111----------------------------", "p=pred"),
    ("limm", "11111100sn10deiiiiiipppmmmmm--tt----uuuuuuuvvvvvvvvvvvvvvvvvvvvv",
     "s=skipinv n=nosched d=extd e=end i=immhi p=pred m=immmid t=bankd u=dst v=immlo"),
    ("emit", "11111011hh10recbttgfno2mmmmmmkppqqssiiiiiiluuuuuuuvvvvvvvwwwwwww",
     "h=immhi r=ext0 e=end c=ext1 b=ext2 t=target g=cut f=vertex n=nosched o=f10 2=nhi m=immmid k=bank0 p=nlo "
     "q=bank1 s=bank2 i=immlo l=f20 u=src0 v=src1 w=src2"),
    ("depthf", "11111011s-11recb----npp---tffa--kkddggggggghhhhhhhiiiiiiijjjjjjj",
     "s=sync r=ext0 e=end c=ext1 b=ext2 n=nosched p=pred t=two_sided f=feedback a=bank0 k=bank1 d=bank2 g=dst "
     "h=src0 i=src1 j=src2"),
    ("ldst", "111oopppsnmycrbakkkkddeetgffihjlqquuvvvvvvvwwwwwwwxxxxxxxzzzzzzz",
     "o=op p=pred s=skipinv n=nosched m=moe y=sync c=cacheext r=ext0 b=ext1 a=ext2 k=count d=am e=mode t=pa "
     "g=range f=size i=dec h=bank0 j=bypass l=drc q=bank1 u=bank2 v=dst w=src0 x=src1 z=src2"),
)

BANK_D = (("r", "o", "pa", "idx1."), ("sa", "c", "index", "idx2."))
BANK_0 = (("r", "pa"), ("o", "sa"))
BANK_12 = (("r", "o", "pa", "sa"), ("idx1.", "c", "#", "idx2."))
V4 = ("xxxx yyyy zzzz wwww xyzw yzww xyzz xxyz xyxy xywz zxyw zwzw yzxz xxyy xzww xyz1".split(),
      "yzxw zwxy xzwy yyww wyzw wzwz xyzx zzww xwzx yyyx yyyz xzyw xxxy zyxw yyzz zzzy".split())
V3 = ("xxx yyy zzz www xyz yzw xxy xyx yyx yyz zxy xzy yzx zyx zzy xy1".split(),
      "xyy yxy xxz yxx xy0 x10 000 111 hhh 222 x00 ? ? ? ? ?".split())
DUAL4 = ("xxxx yyyy zzzz wwww xyzw yzww xyzz xxyz xyxy xywz zxyw zwzw 0000 hhhh 1111 2222".split(),
         "yzxw zwxy xzwy yyww wyzw wzwz xyzx zzww xwzx yyyx yyyz zwzw yzxz xxyy xzww xyz1".split())
DUAL3 = ("xxx yyy zzz www xyz yzw xxy xyx yyx yyz zxy xzy 000 hhh 111 222".split(),
         "xyy yxy xxz yxx xy0 x10 xzy yzx zyx zzy xy1 ? ? ? ? ?".split())
MAD2_SWIZZLE = ("xxxx yyyy zzzz wwww xyzw yzxw xyww zwxy".split(), "xxxx yyyy zzzz wwww xyzw xyyz yyww wyzw".split(),
                "xxxx yyyy zzzz wwww xyzw xzww xxyz xyzz".split())
CHANNELS = "xyzw012h"
FORMATS = ("i8", "i16", "i32", "c10", "f16", "f32", "?6", "?7")
PACK_FORMATS = ("u8", "s8", "o8", "u16", "s16", "f16", "f32", "c10")
NMAD_OPS = ("mul", "add", "frc", "dsx", "dsy", "min", "max", "dp4")
PREDICATES = ("", "p0", "p1", "p2", "p3", "!p0", "!p1", "pn")
VECTOR_PREDICATES = ("", "p0", "p1", "p2", "!p0", "!p1", "!p2", "pn")
SHORT_PREDICATES = ("", "p0", "p1", "!p0")
# fields that say how an instruction is scheduled, not what it computes
SCHEDULING = frozenset({"skipinv", "nosched", "sync"})


@dataclass(frozen=True)
class Pattern:
    name: str
    mask: int
    value: int
    fields: tuple[tuple[str, tuple[int, ...]], ...]


def _compile(name: str, bits: str, legend: str) -> Pattern:
    names = dict(item.split("=") for item in legend.split())
    if len(bits) != 64 or len(set(names.values())) != len(names):
        raise ValueError(f"{name}: broken pattern")
    mask = value = 0
    where: dict[str, list[int]] = {}
    for i, ch in enumerate(bits):
        bit = 63 - i
        if ch in "01":
            mask |= 1 << bit
            value |= int(ch) << bit
        elif ch != "-":
            where.setdefault(names[ch], []).append(bit)
    return Pattern(name, mask, value, tuple((k, tuple(v)) for k, v in where.items()))


_TABLE = tuple(_compile(*p) for p in PATTERNS)


@dataclass(frozen=True)
class Insn:
    """one instruction: name is "?" for a word no pattern covers."""

    word: int
    name: str
    fields: dict[str, int]

    @property
    def end(self) -> bool:
        if self.name == "vmov" and self.fields["kind"]:
            return False  # the bit extends the bank of the tested operand
        return bool(self.fields.get("end", 0))


def decode(word: int) -> Insn:
    for p in _TABLE:
        if word & p.mask == p.value:
            out = {}
            for name, bits in p.fields:
                v = 0
                for bit in bits:
                    v = v << 1 | word >> bit & 1
                out[name] = v
            return Insn(word, p.name, out)
    return Insn(word, "?", {})


def _reg(bank: str, num: int, bits: int, double: bool) -> str:
    """a register operand: the top temporaries name the 128 bit internal registers."""
    if double and bank not in ("c", "#", "index"):
        num = num << 1 & 0xFF
    if bank == "r":
        first = (1 << bits) - (8 if double else 4)
        if num >= first:
            return f"i{(num - first) >> 1 if double else num - first}"
    if bank == "c" and num & 0x40:
        return f"g{num & 0x3F}"
    if bank.startswith("idx"):
        return f"{BANK_12[0][num >> 5 & 3]}[{bank[:-1]}+{num & 0x1F}]"
    return f"{bank}{num}"


class _Text:
    """collects the operands of one instruction and remembers which fields they used."""

    def __init__(self, insn: Insn) -> None:
        self.f = insn.fields
        self.used: set[str] = set(SCHEDULING) | {"end"}
        self.ops: list[str] = []

    def get(self, name: str) -> int:
        self.used.add(name)
        return self.f.get(name, 0)

    def dst(self, bits: int = 7, double: bool = True, mask: str = "mask", rotated: bool = False) -> None:
        text = _reg(BANK_D[self.get("extd")][self.get("bankd")], self.get("dst"), bits, double)
        if mask and mask in self.f:
            m = self.get(mask)
            if rotated:  # bit 0 is w, the rest x to z
                m = m >> 1 | (m & 1) << 3
            text += "." + "".join(c for i, c in enumerate("xyzw") if m >> i & 1)
        self.ops.append(text)

    def src(self, n: int, swizzle: str = "", bits: int = 7, double: bool = True, neg: bool = False,
            absolute: bool = False, num: int | None = None) -> None:
        bank = (BANK_0 if n == 0 else BANK_12)[self.get(f"ext{n}")][self.get(f"bank{n}")]
        raw = self.get(f"src{n}")
        self.add(_reg(bank, raw if num is None else num, bits, double), swizzle, neg, absolute)

    def add(self, text: str, swizzle: str = "", neg: bool = False, absolute: bool = False) -> None:
        text += f".{swizzle}" if swizzle else ""
        text = f"|{text}|" if absolute else text
        self.ops.append(f"-{text}" if neg else text)

    def mod(self, name: str) -> dict[str, bool]:
        m = self.get(name)
        return {"neg": bool(m & 1), "absolute": bool(m & 2)}


def _operands(t: _Text, name: str) -> str:
    """fills the operands of the instruction and returns its mnemonic."""
    get = t.get
    if name == "vmad2":
        t.dst()
        t.src(0, MAD2_SWIZZLE[0][get("sw0lo") | get("sw0hi") << 2], absolute=bool(get("abs0")))
        t.src(1, MAD2_SWIZZLE[1][get("sw1lo") | get("sw1hi") << 2], **t.mod("mod1"))
        t.src(2, MAD2_SWIZZLE[2][get("sw2")], **t.mod("mod2"))
        return "vmad." + ("f16" if get("f16") else "f32")
    if name in ("vnmad32", "vnmad16"):
        t.dst()
        selects = get("sw1") | get("sw1a") << 7 | get("sw1b") << 9 | get("sw1c") << 10
        t.src(1, "".join(CHANNELS[selects >> 3 * i & 7] for i in range(4)), **t.mod("mod1"))
        t.src(2, V4[0][get("sw2")], absolute=bool(get("mod2")))
        return f"v{NMAD_OPS[get('op')]}." + ("f32" if name == "vnmad32" else "f16")
    if name == "vmad":
        table = V4 if get("vec4") else V3
        t.dst()
        t.add(f"i{get('g0')}", table[get("swg0ext")][get("swg0")], bool(get("negg0")), bool(get("absg0")))
        t.src(1, table[get("sw1ext")][get("sw1")], neg=bool(get("neg1")), absolute=bool(get("abs1")))
        t.add(f"i{get('g1')}", table[get("swg1ext")][get("swg1")], bool(get("negg1")), bool(get("absg1")))
        return "vmad4.i" if get("vec4") else "vmad3.i"
    if name == "vdp":
        vec4 = get("vec4")
        t.dst()
        w = CHANNELS[get("sw1w")]
        sw = "".join(CHANNELS[get(f"sw1{c}")] for c in "xyz") + (w if vec4 else "")
        t.src(1, sw, neg=bool(get("neg1")), absolute=bool(get("abs1")))
        t.add(f"i{get('g0')}", (V4 if vec4 else V3)[0][get("swg0")], absolute=bool(get("absg0")))
        return "vdp4" if vec4 else "vdp3"
    if name == "vcomp":
        t.dst(8)
        t.src(1, "xyzw"[get("comp")], bits=8, **t.mod("mod1"))
        kinds = ("f32", "f16", "c10", "?")
        return f"{('rcp', 'rsq', 'log', 'exp')[get('op')]}.{kinds[get('dfmt')]}.{kinds[get('sfmt')]}"
    if name == "vmov":
        fmt, kind = get("fmt"), get("kind")
        vector = fmt in (3, 4, 5)
        sw = V4[0][get("sw")] if vector else ""
        bits = 7 if vector else 6
        t.dst(bits, vector)
        if kind:
            t.used.add("ext0")
            t.f["ext0"] = t.f["end"]
            t.src(0, sw if get("sw0sel") else "", bits, vector)
        t.src(1, sw, bits, vector)
        if kind:
            t.src(2, sw, bits, vector)
            return f"vmovc{'u8' if kind == 2 else ''}.{('eq', 'ne', 'lt', 'le')[get('testhi') << 1 | get('testlo')]}." \
                + FORMATS[fmt]
        return "vmov." + FORMATS[fmt]
    if name == "vpck":
        sfmt, dfmt = get("sfmt"), get("dfmt")
        real = sfmt >= 5
        c0 = get("c0lo") | (get("c0hi") if sfmt == 6 else get("src2") & 1) << 1
        sw = "".join("xyzw"[c] for c in (c0, get("c1"), get("c2"), get("c3")))
        t.dst(7, False)
        t.src(1, sw, double=real, num=None if real else get("src1") << 1 | get("c0hi"))
        if sfmt == 6:
            t.src(2)
        else:
            t.used |= {"src2", "bank2", "ext2"}
        return f"pck.{PACK_FORMATS[dfmt]}.{PACK_FORMATS[sfmt]}" + (".scale" if get("scale") else "")
    if name in ("vtst", "vtstmsk"):
        double = get("sel") == 0
        if name == "vtst":
            t.add(f"p{get('pdst')}")
            if get("wben"):
                t.dst(8 if double else 7, double)
            else:
                t.used |= {"dst", "bankd", "extd"}
        else:
            t.dst(8 if double else 7, double)
        t.src(1, bits=8 if double else 7, double=double, neg=bool(get("neg1")))
        t.src(2, bits=8 if double else 7, double=double)
        cond = ("", "neg", "pos", "?")[get("sign")] + ("", "z", "nz", "?")[get("zero")]
        return f"{'tst' if name == 'vtst' else 'tstmsk'}.{get('sel')}:{get('op')}.{cond or 'always'}"
    if name == "vbw":
        op = {2: ("and", "or"), 3: ("xor", "xor"), 4: ("shl", "rol"), 5: ("shr", "asr")}.get(get("op1"), ("?", "?"))
        t.dst(7, False)
        t.src(1, double=False)
        if get("ext2") and get("bank2") == 2:
            v = get("src2") | get("immmid") << 7 | get("immhi") << 14
            rot = get("rot2")
            v = (v << rot | v >> (32 - rot)) & 0xFFFFFFFF
            t.add(f"#{v ^ (0xFFFFFFFF if get('inv2') else 0):#x}")
        else:
            t.src(2, double=False)
        return op[get("op2")] + (".16" if get("half") else "")
    if name in ("sop2", "sop2m", "sop3", "i8mad", "i16mad", "i32mad", "i32mad2"):
        t.dst(7, False, "mask" if name == "sop2m" else "", rotated=name == "sop2m")
        if name not in ("sop2", "sop2m"):
            t.src(0, double=False)
        t.src(1, double=False)
        t.src(2, double=False)
        return name
    if name == "smp":
        t.add(_reg("pa" if get("pa") else "r", get("dst"), 7, False))
        t.src(0, bits=8)
        t.src(1, bits=8)
        if get("lod"):
            t.src(2, bits=8)
        return f"smp{get('dim') + 1}d.{('raw', '?1', 'f16', 'f32')[get('fconv')]}.{('f32', 'f16', 'c10', '?')[get('fmt0')]}"
    if name == "phas" and get("imm"):
        t.add(f"#{(get('pchi') << 14 | get('pcmid') << 7 | get('pclo')) * 8:#x}")
        t.used |= {"ext1", "ext2", "bank1", "bank2"}
    elif name == "limm":
        t.dst(7, False, "")
        t.add(f"#{get('immlo') | get('immmid') << 21 | get('immhi') << 26:#x}")
    elif name == "br":
        off = get("off") & 0x3FFFF
        t.add(f"{(off ^ 0x20000) - 0x20000:+d}" if get("rel") else f"#{off * 8:#x}")
    elif name == "emit":
        for n in range(3):
            t.src(n)
        return f"emit.t{get('target')}" + (".vertex" if get("vertex") else "")
    elif name == "ldst":
        t.add(_reg("pa" if get("pa") else "r", get("dst"), 7, False))
        for n in range(3):
            t.src(n, double=False)
        return ("?", "ld", "st", "?")[get("op")]
    return name


def format_insn(insn: Insn) -> str:
    if insn.name == "?":
        return f"? {insn.word:016x}"
    t = _Text(Insn(insn.word, insn.name, dict(insn.fields)))
    mnemonic = _operands(t, insn.name)
    pred = ""
    if "pred" in insn.fields:
        t.used.add("pred")
        p = insn.fields["pred"]
        if insn.name in ("vnmad32", "vnmad16", "vmad", "vdp"):
            pred = VECTOR_PREDICATES[p]
        elif insn.name in ("vmad2", "vdual"):
            pred = ("", "p0", "!p0", "pn")[p]
        else:
            pred = (PREDICATES if insn.name not in ("sop2", "sop2m", "sop3", "i8mad", "i16mad", "i32mad", "kill")
                    else SHORT_PREDICATES)[p]
    rest = [f"{k}={v}" for k, v in insn.fields.items() if v and k not in t.used]
    if insn.end:
        rest.append("end")
    return (f"({pred}) " if pred else "") + mnemonic + (" " + ", ".join(t.ops) if t.ops else "") \
        + (f" [{' '.join(rest)}]" if rest else "")


def program(code: bytes) -> Iterator[Insn]:
    """the instructions of code up to and including the first with an end flag."""
    for (word,) in struct.iter_unpack("<Q", code[:len(code) & ~7]):
        insn = decode(word)
        yield insn
        if insn.end:
            return
