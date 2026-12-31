"""the usse2 disassembler, on instruction words from captured ios 7 programs"""

from __future__ import annotations

import pytest

from fourscore_tools import usse2


@pytest.mark.parametrize(
    ("word", "text"),
    [
        (0x40850A3DA01D8000, "pck.u8.f16.scale o0.xyzw, pa0.xyzw [end]"),
        (0x4087002260A01C03, "pck.u8.u8 pa5.w, c56.wxxx [end]"),
        (0x18B18181C04ED143, "vmad4.i o2.xy, i0.wwww, sa6.yzww, i1.zwzw [rmode=3]"),
        (0x10C0F08530047043, "vdp4.f16 o0.x, r2.xyz0, sa6.xyz1"),
        (0x5083100960400180, "or o2, c3, #0x0 [rpt=1]"),
        (0xFCA3800000200000, "limm r1, #0xe0000000"),
        (0xFB24000001200082, "emit.t0 r0, r2, r4 [immlo=4 f20=1 end]"),
        (0xFA44000000000353, "phas #0x1a98"),
        (0xF804014000000000, "nop [end]"),
        # the mask of sop2m is stored rotated: bit 0 of the field is w
        (0x91810802A0002100, "sop2m pa0.w, pa66, #0 [mod1=1]"),
        (0x90807180B80001C6, "sop2m r64.xyz, pa3, sa70 [sel1=6]"),
    ],
)
def test_captured_words(word: int, text: str) -> None:
    assert usse2.format_insn(usse2.decode(word)) == text


def test_any_word_decodes() -> None:
    """an unknown form is shown as such, it never raises"""
    word = 1
    for _ in range(20000):
        word = (word * 6364136223846793005 + 1442695040888963407) & 0xFFFFFFFFFFFFFFFF
        assert usse2.format_insn(usse2.decode(word))
