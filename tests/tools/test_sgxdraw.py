"""tests for the sgx535 draw decoder, on a capture built here: one render whose vdm stream has a ta state
program, a textured draw and the terminate word, with every word taken from a real capture."""

from __future__ import annotations

import struct
from pathlib import Path

import pytest

from fourscore_tools import cli, sgxdraw, sgxdump, sgxprog

PACKET = 0x84810000
STREAM = 0x90000000
STATE_PDS = 0x9808C2C0
TA_BLOCK = 0x9808C254
VERTEX_PDS = 0x9808C300
STREAM_UV = 0x9808C350
INDICES = 0x9809E000
PIXEL_PDS = 0x8C000060
TEXTURE = 0x9D094000

# the capture's state program (doutd of the block, doutu of the emit task) and textured pixel program
STATE_CODE = (0x07030223, 0x07040345, 0xAF000000)
PIXEL_CODE = (0x07000365, 0x070418A2, 0x07042364, 0xAF000000)
VERTEX_CODE = (0x67800072, 0x2F032343, 0x030403E5, 0xAF000000)


def program(ds0: list[int], ds1: list[int], code: tuple[int, ...]) -> bytes:
    """a 12 data word pds program (ds0 8, ds1 4) with its code at +0x30."""
    return struct.pack("<12I", *(ds0 + [0] * (8 - len(ds0))), *(ds1 + [0] * (4 - len(ds1)))) \
        + struct.pack(f"<{len(code)}I", *code)


def ta_block() -> bytes:
    words = [0x0000DFC7, 0x01D00300, 0x000000F0, 0x0E000000,
             0x0C000006 + 4, 0x1E078001, 0x0C000006,
             0x80000027, 0x0000003B,
             0x43A00000, 0x43A00000, 0x43F00000, 0x43F00000, 0x3F000000, 0x3F000000,
             0, 0x06001000, 0x3727C5AC, 0x00088000, 0x00000001, 0]
    return struct.pack(f"<{len(words)}I", *words)


def pages() -> dict[int, bytearray]:
    mem: dict[int, bytearray] = {}

    def put(addr: int, data: bytes) -> None:
        for i, b in enumerate(data):
            page = mem.setdefault((addr + i) & ~0xFFF, bytearray(0x1000))
            page[(addr + i) & 0xFFF] = b

    put(STREAM, struct.pack("<2I", 0x40000000 | STATE_PDS >> 4, 0x0C02A206)
        + struct.pack("<6I", 0x81C00006, INDICES, 0xA0000000, 0x003FFFFF, 0x70000000 | VERTEX_PDS >> 4, 0x03800103)
        + struct.pack("<I", sgxdraw.VDM_END))
    put(STATE_PDS, program([TA_BLOCK, 0x00C00026, 0x00204403], [], STATE_CODE))
    put(TA_BLOCK, ta_block())
    put(VERTEX_PDS, program([STREAM_UV, 0x00000C01, 0x00001703], [0x18], VERTEX_CODE))
    put(INDICES, struct.pack("<6H", 0, 1, 2, 3, 4, 5))
    put(PIXEL_PDS, program([0x00105F02, 0, 0x83E4007F, 0x6C27F3BF], [0x20, 0x0C00F900, TEXTURE, 0], PIXEL_CODE))
    return mem


def capture() -> bytes:
    packet = bytearray(0x2C0)
    struct.pack_into("<I", packet, 0, 0x2C0)
    struct.pack_into("<I", packet, sgxprog.VDM_STREAM_WORD, STREAM)
    full = struct.pack("<3I", sgxdump.FULL_MAGIC, 3, len(pages()))
    for dva, data in sorted(pages().items()):
        full += struct.pack("<3I", dva, 0x40000000 | dva & 0x0FFFFFFF, 0) + bytes(data)
    rec = struct.pack("<5I", sgxdump.RECORD_MAGIC, 1, 3, PACKET, 1) \
        + struct.pack("<5I", PACKET, 0, 0x48010000, 0, len(packet)) + bytes(packet)
    return sgxdump.FILE_MAGIC + full + rec


def test_walk_render_decodes_state_draw_and_end() -> None:
    (rec,) = sgxdump.parse(capture())
    rd = sgxdraw.walk_render(rec)
    assert rd.ended and not rd.unknown
    state, draw = rd.entries
    assert isinstance(state, sgxdraw.StateEntry) and isinstance(draw, sgxdraw.Draw)
    assert state.addr == STATE_PDS
    assert state.dmas == [(TA_BLOCK, 0x00C00026)]
    assert draw.primitive == "list" and draw.count == 6 and draw.index_size == 2
    assert draw.vertex_pds == VERTEX_PDS and draw.vertices_per_task == 8
    assert sgxdraw.read_indices(rec, draw) == [0, 1, 2, 3, 4, 5]
    assert draw.streams == [(STREAM_UV, 0x00000C01)]


def test_ta_state_groups_follow_the_header() -> None:
    (rec,) = sgxdump.parse(capture())
    ta = sgxdraw.read_ta_state(rec.read, TA_BLOCK)
    assert ta is not None
    assert ta.word("ispa") == 0x01D00300 and ta.word("ispb") == 0xF0 and ta.word("ispc") == 0x0E000000
    assert ta.groups["region"] == (0x80000027, 0x3B)
    assert ta.word("wclamp") == 0x3727C5AC
    assert ta.groups["tsp"] == (1, 0)
    assert ta.unknown_header_bits == 0
    text = "\n".join(ta.describe())
    assert "depth always nowrite pass opaque" in text and "region x 0..39 y 0..59" in text


def test_pixel_program_texture_words() -> None:
    (rec,) = sgxdump.parse(capture())
    pix = sgxdraw.read_pixel_program(rec, 0x0C000006)
    assert pix.addr == PIXEL_PDS and pix.rows == 3
    assert pix.iterators[0][0] == 0x0C00F900
    (tex,) = pix.textures
    assert (tex.width, tex.height, tex.pitch) == (640, 960, 640)
    assert tex.format == 0x0C and tex.layout == 3 and tex.address == TEXTURE
    assert not tex.min_linear and not tex.mag_linear


@pytest.mark.parametrize(("t0", "pitch"), [(0x83E000BF, 192), (0x83E01437, 56), (0x83E01403, 4), (0x83E4007F, 640),
                                         (0x83E0011F, 288), (0x83E4000F, 528)])
def test_texture_pitch_field(t0: int, pitch: int) -> None:
    assert sgxdraw.TextureState((t0, 0x6C000000, 0, 0)).pitch == pitch


def test_missing_ta_block_header_is_rejected() -> None:
    assert sgxdraw.read_ta_state(lambda a, n: struct.pack("<I", 0x12345678), 0) is None
    assert sgxdraw.read_ta_state(lambda a, n: None, 0) is None


def test_cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "sgx.dump"
    path.write_bytes(capture())
    assert cli.main(["sgx-draws", str(path), "--full"]) == 0
    out = capsys.readouterr().out
    assert "1 draws" in out and "640x960 bgra8888 linear pitch 640" in out and "indices 0 1 2 3 4 5" in out


def test_twiddled_texture_size_is_log2() -> None:
    tex = sgxdraw.TextureState((0x03FE1400, 0x0C0A0001, 0x980DE000, 0))
    assert (tex.width, tex.height, tex.layout, tex.format) == (1024, 2, 0, 0x0C)
    assert "bgra8888 twiddled" in tex.describe()
