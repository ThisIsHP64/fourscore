"""tests for following a captured render to its pds and usse programs, on a capture built here from
words of a real one (session 39)."""

from __future__ import annotations

import struct
from pathlib import Path

import pytest

from fourscore_tools import cli, macho, sgxdump, sgxprog

from conftest import FIRMWARE
from test_pds import PIXEL_EVENT, VERTEX_FETCH, VERTEX_FETCH4

PACKET = 0x84819340
CMD = 0x84834000
VDM = 0x90000000
PIXEL_EVENT_DVA = 0x9808C000
VERTEX_DVA = 0x9808C2E0
VERTEX4_DVA = 0x98092460
CODE_BASE = 0x94000000
TARGET = 0xE03C0000
TARGET_PA = 0x5F258000
KERNELCACHE = FIRMWARE / "decrypted" / "kernelcache.release.n90.macho"


def words(n: int, at: dict[int, int] | None = None, head: list[int] | None = None) -> bytes:
    out = (head or []) + [0] * (n - len(head or []))
    for off, value in (at or {}).items():
        out[off // 4] = value
    return struct.pack(f"<{n}I", *out)


def block(dva: int, depth: int, data: bytes) -> bytes:
    return struct.pack("<5I", dva, depth, dva & 0x0FFFFFFF, 0, len(data)) + data


def code_page() -> bytes:
    page = bytearray(sgxdump.PAGE)
    progs = {
        0x4E0: [(0x00000000, 0xF8348000)],
        0x4F0: [(0x00000000, 0xFCA00000), (0x81200000, 0xFB260000)],
        0x560: [(0x00000000, 0xFCA00000), (0x003BF27F, 0xFCA00010), (0x005F8000, 0xFCA000F0),
                (0x007C0000, 0xFCA38010), (0x04200080, 0xFB200000), (0x01208180, 0xFB240000)],
        0x590: [(0xA2840A00, 0x40A401BE)],
    }
    for off, insns in progs.items():
        for i, (lo, hi) in enumerate(insns):
            struct.pack_into("<II", page, off + i * 8, lo, hi)
    return bytes(page)


def capture(with_page: bool = True, vdm: list[int] | None = None) -> bytes:
    bases = [0] * sgxdump.USE_CODE_BASES
    bases[2] = CODE_BASE >> 7
    out = sgxdump.FILE_MAGIC
    out += struct.pack(f"<2I{len(bases)}I", sgxdump.BASE_MAGIC, 3, *bases)
    out += struct.pack("<3I2I", sgxdump.MAP_MAGIC, 3, 1, TARGET, TARGET_PA)
    if with_page:
        out += struct.pack("<5I", sgxdump.PAGE_MAGIC, 3, CODE_BASE, 0x5E000000, 0) + code_page()
    blocks = [
        block(PACKET, 0, words(0x2C0 // 4, {sgxprog.RENDER_CMD_WORD: CMD, sgxprog.VDM_STREAM_WORD: VDM})),
        block(CMD, 1, words(0x80, {sgxprog.PIXEL_EVENT_ADDR: PIXEL_EVENT_DVA, sgxprog.PIXEL_EVENT_ROWS: 4})),
        block(VDM, 1, words(0x80, head=vdm or [0x79808C2E, 0x05800703, 0x79808C2E, 0x05800703])),
        block(PIXEL_EVENT_DVA, 2, words(0x80, head=PIXEL_EVENT)),
        block(VERTEX_DVA, 2, words(0x80, head=VERTEX_FETCH)),
        block(VERTEX4_DVA, 2, words(0x80, head=VERTEX_FETCH4)),
    ]
    out += struct.pack("<5I", sgxdump.RECORD_MAGIC, 1, 3, PACKET, len(blocks)) + b"".join(blocks)
    return out


def test_dump_reads_bases_and_code_pages() -> None:
    rec = sgxdump.parse(capture())[0]
    assert rec.code_base(2) == CODE_BASE
    assert rec.code_base(0) == 0
    assert rec.read(CODE_BASE + 0x560, 8) == struct.pack("<II", 0x00000000, 0xFCA00000)
    assert rec.read(CODE_BASE + 0xFFC, 8) is None
    assert rec.pa_of(TARGET + 0x10) == TARGET_PA + 0x10


def test_usse_address() -> None:
    bases = {2: CODE_BASE, 3: 0x84000000}
    assert sgxprog.usse_address(bases.__getitem__, 0x5602) == CODE_BASE + 0x560
    assert sgxprog.usse_address(bases.__getitem__, 0x00206003) == 0x84000600
    # bits 8 to 18 are offset units 0-10 (code past 4, 8 and 16 KB of the window), bits 4-7 units 11-14, bit 19
    # and up flags
    assert sgxprog.usse_address(bases.__getitem__, 0x00010D02) == CODE_BASE + 0x10D0
    assert sgxprog.usse_address(bases.__getitem__, 0x00026502) == CODE_BASE + 0x2650
    assert sgxprog.usse_address(bases.__getitem__, 0x00065102) == CODE_BASE + 0x6510
    assert sgxprog.usse_address(bases.__getitem__, 0x00186B02) == CODE_BASE + 0x6B0
    assert sgxprog.usse_address(bases.__getitem__, 0x0007EC02) == CODE_BASE + 0x7EC0
    assert sgxprog.usse_address(bases.__getitem__, 0x00006312) == CODE_BASE + 0x8630
    assert sgxprog.usse_address(bases.__getitem__, 0x0000DA32) == CODE_BASE + 0x18DA0


def test_render_programs_find_the_target() -> None:
    rp = sgxprog.render_programs(sgxdump.parse(capture())[0])
    assert rp is not None
    assert rp.pixel_event == PIXEL_EVENT_DVA
    assert [t.addr for t in rp.tasks] == [CODE_BASE + 0x4E0, CODE_BASE + 0x560, CODE_BASE + 0x4F0]
    assert rp.tasks[0].code is not None and len(rp.tasks[0].code) == 1
    assert rp.pbe == [0, 0x3BF27F, 0x1FF8000, TARGET]
    assert rp.target == TARGET


def test_render_without_code_has_no_target() -> None:
    rp = sgxprog.render_programs(sgxdump.parse(capture(with_page=False))[0])
    assert rp is not None and rp.target is None
    assert all(t.code is None for t in rp.tasks)


def test_vdm_programs() -> None:
    rec = sgxdump.parse(capture())[0]
    progs = sgxprog.vdm_programs(rec)
    assert len(progs) == 2
    entry, prog = progs[0]
    assert entry.kind == 7 and entry.program == VERTEX_DVA
    assert prog is not None and prog.ds1[0] == 0x14
    text = sgxprog.format_render(rec)
    assert "target 0xe03c0000" in text
    assert "doutu 0x00005902 -> usse 0x94000590" in text
    # a repeated program is listed once
    assert text.count("mul16 ds1[0x32], in0, ds1[0]") == 1


def test_vdm_info_words_size_the_data() -> None:
    assert sgxprog.vdm_vertex_data_words(0x07800705) == 20
    assert sgxprog.vdm_vertex_data_words(0x03800103) == 12
    assert sgxprog.vdm_state_data_words(0x0C014108) == 12
    assert sgxprog.vdm_state_data_words(0) == sgxprog.VDM_DATA_WORDS


def test_vdm_programs_size_a_draw_vertex_fetch_by_its_info_word() -> None:
    # a draw (three pairs) whose vertex pointer has top nibble 4 (five vertices per task), then a state entry
    draw = [0x81C00018, 0x9809E000, 0xA0000000, 0x003FFFFF, 0x49809246, 0x07800705]
    rec = sgxdump.parse(capture(vdm=draw + [0x49808C2E, 0x0C014108]))[0]
    progs = sgxprog.vdm_programs(rec)
    assert [e.program for e, _ in progs] == [VERTEX4_DVA, VERTEX_DVA]
    fetch = progs[0][1]
    assert fetch is not None and fetch.ds1[0] == 0x24 and fetch.ds0[8:10] == [0x00018002, 0x00000305]
    assert "doutu 0x00018002 -> usse 0x94001800" in sgxprog.format_render(rec)


def test_cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "sgx.dump"
    path.write_bytes(capture())
    assert cli.main(["sgx-disasm", str(path), "--targets"]) == 0
    assert "target 0xe03c0000  pa 0x5f258000" in capsys.readouterr().out
    assert cli.main(["sgx-disasm", str(path)]) == 0
    assert "pixel event pds 0x9808c000" in capsys.readouterr().out
    assert cli.main(["sgx-disasm", str(path), "--index", "7"]) == 1
    empty = tmp_path / "empty.dump"
    empty.write_bytes(sgxdump.FILE_MAGIC)
    assert cli.main(["sgx-disasm", str(empty)]) == 1


def test_kext_programs_reject_other_images() -> None:
    with pytest.raises(macho.MachOError):
        sgxprog.kext_programs(b"\x00" * 64)


def test_kext_programs_on_real_kernelcache(capsys: pytest.CaptureFixture[str]) -> None:
    # the decrypted kernelcache is user supplied and never committed
    if not KERNELCACHE.is_file():
        pytest.skip("decrypted kernelcache not present in firmware/decrypted/")
    progs = sgxprog.kext_programs(KERNELCACHE.read_bytes())
    assert [p[0] for p in progs] == [f"ukernel{i}" for i in range(5)]
    assert cli.main(["sgx-disasm", "--ukernel", "--stats", str(KERNELCACHE)]) == 0
    assert capsys.readouterr().out.count("fully explained (100.0%)") == 5
