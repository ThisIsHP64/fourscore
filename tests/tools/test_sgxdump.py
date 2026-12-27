"""tests for the sgx535 packet capture reader, on captures built here in the emulator's format."""

from __future__ import annotations

import struct
from pathlib import Path

import pytest

from fourscore_tools import cli, sgxdump

PACKET = 0x84810000
SLOT = 0x8480D000
SURFACE_DVA = 0x85000000
SURFACE_PA = 0x4A000000


def block(dva: int, depth: int, pa: int, data: bytes) -> bytes:
    return struct.pack("<5I", dva, depth, pa & 0xFFFFFFFF, pa >> 32, len(data)) + data


def record(kind: int, kick: int, packet: int, blocks: list[bytes]) -> bytes:
    return struct.pack("<5I", sgxdump.RECORD_MAGIC, kind, kick, packet, len(blocks)) + b"".join(blocks)


def words(n: int, **at: int) -> bytes:
    """n little endian words, zero except the ones given as o<hex offset>=value."""
    out = [0] * n
    for key, value in at.items():
        out[int(key[1:], 16) // 4] = value
    return struct.pack(f"<{n}I", *out)


def mapping(kick: int, pairs: list[tuple[int, int]]) -> bytes:
    flat = [v for pair in pairs for v in pair]
    return struct.pack(f"<3I{len(flat)}I", sgxdump.MAP_MAGIC, kick, len(pairs), *flat)


def capture() -> bytes:
    render = words(0x2C0 // 4, o0=0x2C0, o4=0x73, o90=1, o94=7, o98=0x84809000, o100=SLOT, o104=SURFACE_DVA + 0x40)
    slot = words(0x200 // 4, o94=SLOT + 0x19C, o19c=1)
    xfer = words(0x4C0 // 4, o68=0x4C0, o70=1, o74=8, o4=SURFACE_DVA)
    surf = bytes(0x200)
    return (sgxdump.FILE_MAGIC
            + mapping(5, [(PACKET, 0x48010000), (SURFACE_DVA, SURFACE_PA), (0x90000000, 0x4B000000)])
            + record(1, 5, PACKET, [block(PACKET, 0, 0x48010000, render), block(SLOT, 1, 0x4800D000, slot),
                                    block(SURFACE_DVA + 0x40, 1, SURFACE_PA + 0x40, surf)])
            + record(2, 6, PACKET + 0x2C0, [block(PACKET + 0x2C0, 0, 0x480102C0, xfer),
                                            block(SURFACE_DVA, 1, SURFACE_PA, surf)]))


def test_parse_records_and_blocks() -> None:
    recs = sgxdump.parse(capture())
    assert [r.kind_name for r in recs] == ["render", "transfer"]
    assert [r.index for r in recs] == [0, 1]
    assert recs[0].kick == 5
    assert recs[0].body.word(0x90) == 1
    assert recs[0].body.word(0x2C0) is None
    assert recs[0].block(SLOT) is not None
    assert recs[0].pa_of(SLOT + 0x19C) == 0x4800D19C
    assert recs[0].pa_of(0x12345678) is None


def test_truncated_record_ends_the_list() -> None:
    blob = capture()
    recs = sgxdump.parse(blob[:-100])
    assert len(recs) == 1


def test_bad_magic() -> None:
    with pytest.raises(sgxdump.DumpError):
        sgxdump.parse(b"nope")
    with pytest.raises(sgxdump.DumpError):
        sgxdump.parse(sgxdump.FILE_MAGIC + bytes(20))


def test_format_record_names_fields_and_surfaces() -> None:
    rec = sgxdump.parse(capture())[0]
    text = sgxdump.format_record(rec, [sgxdump.Surface.parse(f"fb=0x{SURFACE_PA:x}:0x1000")])
    assert "+0x090 0x00000001  stamp record count" in text
    assert f"+0x100 0x{SLOT:08x}  -> pa 0x04800d000" in text
    assert "[fb]" in text
    # zero words without a known meaning are left out
    assert "+0x008" not in text
    assert "+0x008" in sgxdump.format_record(rec, zeros=True)


def test_format_block_skips_zero_rows() -> None:
    rec = sgxdump.parse(capture())[0]
    slot = rec.block(SLOT)
    assert slot is not None
    text = sgxdump.format_block(slot)
    assert "+0x080" in text and "+0x180" in text
    assert "+0x000" not in text


def test_diff_reports_constant_and_pointer_words() -> None:
    recs = [r for r in sgxdump.parse(capture()) if r.kind == sgxdump.KIND_RENDER]
    stats = {s.offset: s for s in sgxdump.word_stats(recs)}
    assert stats[0x100].pointers == 1
    assert stats[0x4].distinct == 1
    text = sgxdump.format_diff(recs)
    assert "+0x100    const ptr 1/1" in text
    assert sgxdump.format_diff([]) == "no packets"


def test_surface_spec() -> None:
    s = sgxdump.Surface.parse("fb=0x1000:0x200")
    assert s.contains(0x11FF) and not s.contains(0x1200)
    with pytest.raises(ValueError):
        sgxdump.Surface.parse("fb")


def test_cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "sgx.bin"
    path.write_bytes(capture())
    assert cli.main(["sgx-dump", str(path), "--kind", "transfer", "--blocks", "1"]) == 0
    out = capsys.readouterr().out
    assert "#1 transfer" in out and "#0 render" not in out
    assert "block 0x85000000" in out
    assert cli.main(["sgx-dump", str(path), "--diff"]) == 0
    assert "1 render packets" in capsys.readouterr().out
    bad = tmp_path / "bad.bin"
    bad.write_bytes(b"junk")
    assert cli.main(["sgx-dump", str(bad)]) == 1


def test_mapping_translates_uncaptured_words() -> None:
    rec = sgxdump.parse(capture())[0]
    assert rec.mapping.kick == 5
    assert rec.pa_of(0x90000010) == 0x4B000010
    assert rec.pa_of(0x90001000) is None


def test_search_finds_words_into_a_surface(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    recs = sgxdump.parse(capture())
    hits = sgxdump.search(recs, [sgxdump.Surface("fb", SURFACE_PA, 0x1000)])
    assert [(h.record, h.block, h.offset) for h in hits] == [(0, PACKET, 0x104), (1, PACKET + 0x2C0, 0x4)]
    assert "no words" in sgxdump.format_hits([])
    path = tmp_path / "sgx.bin"
    path.write_bytes(capture())
    assert cli.main(["sgx-dump", str(path), "--search"]) == 1
    assert cli.main(["sgx-dump", str(path), "--search", "--surface", f"fb=0x{SURFACE_PA:x}:0x1000"]) == 0
    assert "[fb]" in capsys.readouterr().out


def full(pages: list[tuple[int, int, bytes]]) -> bytes:
    out = struct.pack("<3I", sgxdump.FULL_MAGIC, 9, len(pages))
    for dva, pa, data in pages:
        out += struct.pack("<3I", dva, pa & 0xFFFFFFFF, pa >> 32) + data.ljust(sgxdump.PAGE, b"\0")
    return out


def test_full_snapshot_belongs_to_the_next_record_only() -> None:
    texture = 0x9D000000
    blob = (sgxdump.FILE_MAGIC
            + full([(texture, 0x4C000000, words(4, o8=0x11223344)), (texture + 0x1000, 0x4C001000, words(1, o0=7))])
            + record(1, 9, PACKET, [block(PACKET, 0, 0x48010000, words(0x10, o0=0x40))])
            + record(1, 10, PACKET + 0x40, [block(PACKET + 0x40, 0, 0x48010040, words(0x10, o0=0x40))]))
    first, second = sgxdump.parse(blob)
    assert first.read(texture + 8, 4) == struct.pack("<I", 0x11223344)
    # a read across the page boundary joins the two snapshot pages
    assert first.read(texture + 0xFFC, 8) == bytes(4) + struct.pack("<I", 7)
    # captured blocks still win over the snapshot
    assert first.read(PACKET, 4) == struct.pack("<I", 0x40)
    assert second.read(texture + 8, 4) is None


def test_truncated_full_snapshot_ends_the_list() -> None:
    blob = sgxdump.FILE_MAGIC + full([(0x9D000000, 0x4C000000, b"")])[:-16]
    assert sgxdump.parse(blob) == []


def test_registers_belong_to_the_records_after_them() -> None:
    regs = struct.pack("<3I3I", sgxdump.REGS_MAGIC, 9, 3, 0x11, 0x22, 0x33)
    render = record(1, 9, PACKET, [block(PACKET, 0, 0x48010000, words(0x10, o0=0x40))])
    before, after = sgxdump.parse(sgxdump.FILE_MAGIC + render + regs + render)
    assert before.regs == ()
    assert after.regs == (0x11, 0x22, 0x33)


def test_truncated_registers_end_the_list() -> None:
    regs = struct.pack("<3I3I", sgxdump.REGS_MAGIC, 9, 3, 0x11, 0x22, 0x33)
    render = record(1, 9, PACKET, [block(PACKET, 0, 0x48010000, words(0x10, o0=0x40))])
    assert len(sgxdump.parse(sgxdump.FILE_MAGIC + render + regs[:-4])) == 1
