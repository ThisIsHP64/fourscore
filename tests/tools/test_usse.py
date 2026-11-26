"""tests for the usse decoder, on instructions from the microkernel and the captured gl shader page."""

from __future__ import annotations

import struct

import pytest

from fourscore_tools import usse

# the end of tile program at usse 0x94000560: loads the four pbe state words and emits them
EOT = [(0x00000000, 0xFCA00000), (0x003BF27F, 0xFCA00010), (0x005F8000, 0xFCA000F0),
       (0x007C0000, 0xFCA38010), (0x04200080, 0xFB200000), (0x01208180, 0xFB240000)]


def code(pairs: list[tuple[int, int]]) -> bytes:
    return b"".join(struct.pack("<II", lo, hi) for lo, hi in pairs)


@pytest.mark.parametrize(("lo", "hi", "text"), [
    (0x007C0000, 0xFCA38010, "limm r3, #0xe03c0000  [skipinv]"),
    (0x00000000, 0xF8348000, "ptoff  [end]"),
    (0x01208180, 0xFB240000, "emit.t0 r2, r3, r0  [end f3_20 imm=0x4]"),
    (0x00000000, 0xF8000140, "nop"),
    (0xA0000000, 0x28A12001, "mov o0, pa0  [skipinv rcnt rpt=3]"),
    (0xA2840A00, 0x40A401BE, "pck.f32.u8 pa20, pa20, pa0  [skipinv end scale rcnt]"),
    # the 535's fmad16 (glprobe cases 35 and 36): rcnt repeat, h7 negates src0, h18 ends
    (0xF0000287, 0x30A01006, "fmad16 pa0, pa0, sa5, sa7  [skipinv rcnt rpt=2]"),
    (0xF0000287, 0x30A01086, "fmad16 pa0, -pa0, sa5, sa7  [skipinv rcnt rpt=2]"),
    (0x70001689, 0x30821005, "fmad16 o0, pa0, c45, sa9  [skipinv]"),
    (0x90A1C2B0, 0x30A51006, "fmad16 pa5, pa7, pa5, c48  [skipinv end rcnt rpt=2]"),
    # hw 3 on the 535 is a two source min / max (glprobe cases 21 and 38)
    (0xA0E0284E, 0x18C41002, "fmin pa7, pa8.f16.lo, pa7.f16.lo  [skipinv end fmt]"),
    # h7 negates an fmad's src0 (glprobe case 39's `1.0 - b`)
    (0x51A15A34, 0x00A33086, "fmad pa13, -pa5, c52, c52  [skipinv rcnt rpt=4]"),
])
def test_decode_known_words(lo: int, hi: int, text: str) -> None:
    insn = usse.decode(lo, hi)
    assert insn.text == text
    assert insn.unexplained == 0


def test_end_flag_last_in_brackets() -> None:
    assert usse.decode(0x00000000, 0xF8348000).end
    assert usse.decode(0xA2840A00, 0x40A401BE).end
    assert not usse.decode(0x00000000, 0xF8000140).end


def test_limm_accessor() -> None:
    insns = usse.decode_program(code(EOT))
    assert [usse.limm(i) for i in insns[:4]] == [("r0", 0), ("r1", 0x3BF27F), ("r2", 0x1FF8000), ("r3", 0xE03C0000)]
    assert usse.limm(insns[4]) is None


def test_program_indices_and_errors() -> None:
    insns = usse.decode_program(code(EOT), first_index=0xAC)
    assert [i.index for i in insns] == list(range(0xAC, 0xB2))
    with pytest.raises(usse.UsseError):
        usse.decode_program(b"\x00" * 12)


def test_stats_and_listing() -> None:
    insns = usse.decode_program(code(EOT))
    stats = usse.Stats.collect(insns)
    assert stats.count[0x1F] == 6
    assert "6 instructions, 6 fully explained (100.0%)" in stats.format()
    listing = usse.disassemble(code(EOT), label=lambda i: "eot" if i == 0 else None)
    assert listing.splitlines()[0] == "eot:"
    assert "emit.t0 r0, r1, r0" in listing
