"""tests for the pds decoder, on programs captured from the ios 5 gl driver (session 39 capture)."""

from __future__ import annotations

import struct

import pytest

from fourscore_tools import pds

# the pixel event program at 0x9808c000: 16 data words, then code
PIXEL_EVENT = [
    0x00004E02, 0x00000000, 0x00004F02, 0x08000000, 0x0007F800, 0x10000000, 0x07F80000, 0x08000000,
    0x00000000, 0x18000000, 0x00005602, 0x20000000, 0x00000008, 0x00000002, 0x00000004, 0x00000000,
    0xCF821070, 0x8700C100, 0x90000005, 0x07000305, 0xAF000000, 0xCF821470, 0x8700C100, 0x90000013,
    0xF7800B70, 0xCF08C070, 0xC70AC030, 0xF7800B70, 0xCF0CC070, 0xC760C030, 0xF7811970, 0xCF0EC070,
    0xC760C030, 0x07603605, 0xAF000000, 0xCF821870, 0x8700C100, 0x90000017, 0x07040385, 0xAF000000,
]
# a vertex fetch program (vdm entry 79808c2e): 12 data words, then code
VERTEX_FETCH = [
    0x9808C330, 0x00001400, 0x9808C334, 0x00001803, 0x00005902, 0x000000B7, 0x00006302, 0x000000CB,
    0x00000014, 0x00000000, 0x00000000, 0x00000000,
    0x67800072, 0x2F032343, 0x2F072343, 0x030803E5, 0xAF000000,
]
# a four stream vertex fetch (google.com in safari, vdm info 07800705): 20 data words, ds1[4..7] hold stale code
# of an earlier two stream program and ds0[8..9] the doutu words, then code at +0x50
VERTEX_FETCH4 = [
    0x980924D0, 0x00000801, 0x980924D8, 0x00000C01, 0x980924E0, 0x00001400, 0x980924E4, 0x00001803,
    0x00000024, 0x00000000, 0x00000000, 0x00000000, 0x67800072, 0x2F032343, 0x2F072343, 0x030803E5,
    0x00018002, 0x00000305, 0x00000000, 0x00000000,
    0x67800072, 0x2F032343, 0x2F072343, 0x2F0B2343, 0x2F0F2343, 0x031003E5, 0xAF000000,
]


def blob(words: list[int]) -> bytes:
    return struct.pack(f"<{len(words)}I", *words)


def test_decode_forms() -> None:
    assert pds.decode(0x07030223).text == "doutd ds0[0], ds0[1], ds0[0], ds0[1]  [r2=0x18]"
    assert pds.decode(0x67800072).text == "mul16 ds1[0x32], in0, ds1[0]"
    assert pds.decode(0x8700C100).text == "tst ds1[0x30]"
    bra = pds.decode(0x90000013)
    assert bra.text == "(p0) bra #0x13" and bra.target == 0x13
    assert pds.decode(0xF7811970).text == "shl ds1[0x30], in1, #0x19"
    assert pds.decode(pds.HALT).halt


def test_dout_sources_and_unknown_targets() -> None:
    insn = pds.decode(0x07603605)
    assert insn.dest == 5
    assert insn.sources == ((1, 2), (1, 3), (0, 0x30), (0, 0x30))
    assert pds.decode(0x00000000).unexplained == 0x1F


def test_sgx535_layout_is_ds0_then_ds1() -> None:
    prog = pds.decode_program(blob(PIXEL_EVENT), 16)
    assert prog.ds0 == PIXEL_EVENT[:8]
    assert prog.ds1 == PIXEL_EVENT[8:16]
    assert prog.code[-1].halt and len(prog.code) == 24
    assert not any(i.unexplained for i in prog.code)


def test_douts_resolve_data_words() -> None:
    prog = pds.decode_program(blob(PIXEL_EVENT), 16)
    tasks = prog.douts(5)
    assert [values[0] for _, values in tasks] == [0x4E02, 0x5602, 0x4F02]
    # the end of tile task's third word is computed at run time
    assert tasks[1][1] == [0x5602, 0x20000000, None, None]


def test_vertex_fetch_twelve_word_segment() -> None:
    prog = pds.decode_program(blob(VERTEX_FETCH), 12)
    assert prog.ds1[0] == 0x14
    assert [i.text.split()[0] for i in prog.code] == ["mul16", "doutd.x2.s27", "doutd.x2.s27", "doutu.cc3", "halt"]


def test_twenty_word_segment_interleaves_eight_at_a_time() -> None:
    prog = pds.decode_program(blob(VERTEX_FETCH4), 20)
    assert prog.ds0 == VERTEX_FETCH4[:8] + VERTEX_FETCH4[16:20]
    assert prog.ds1 == VERTEX_FETCH4[8:16]
    assert len(prog.douts(3)) == 4
    [(_, task)] = prog.douts(5)
    assert task[:2] == [0x00018002, 0x00000305]


def test_find_code_start_skips_stale_code_in_ds0() -> None:
    # stale code left in unused ds0 words must not be taken for the program
    stale = [0x9808C650, 0x00000008, 0x00202C03, 0, 0x07030223, 0x07040345, 0xAF000000, 0xBF800000,
             0, 0x00000C01, 0x9808C6F8, 0x00001803, 0x07030223, 0x07040345, 0xAF000000, 0]
    assert pds.find_code_start(blob(stale)) == 48
    assert pds.find_code_start(blob(PIXEL_EVENT)) == 64


def test_errors_and_format() -> None:
    with pytest.raises(pds.PdsError):
        pds.decode_code(b"\x00\x00\x00")
    with pytest.raises(pds.PdsError):
        pds.decode_program(blob([0] * 4), 12)
    text = pds.format_program(pds.decode_program(blob(VERTEX_FETCH), 12))
    assert text.splitlines()[0].startswith("ds0: 9808c330")
    assert "doutu.cc3 ds0[4], ds0[5], ds1[1], ds1[1]" in text
