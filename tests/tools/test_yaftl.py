from __future__ import annotations

import struct
from pathlib import Path

import pytest

from fourscore_tools import nandcrypto as nc
from fourscore_tools import nandimg as ni
from fourscore_tools import vsvfl, yaftl


class _Reader:
    """walks the image the way yaftl does at mount: vfl context, control block, slot, index page."""

    def __init__(self, w: nc.FlashWriter) -> None:
        self.w = w

    def vpage(self, vpn: int, key: nc.PageKey = nc.PageKey.META,
              tweak: int | None = None) -> tuple[bool, bytes, bytes]:
        loc = vsvfl.virtual_to_physical(vpn)
        return self.w.read(loc.ce, loc.row, key, tweak)

    def context(self) -> bytes:
        ok, page, _ = self.w.read(0, 16 * ni.PAGES_PER_BLOCK, nc.PageKey.META)
        assert ok
        ctrl = struct.unpack_from("<3H", page, 0x69A)
        ok, _, meta = self.vpage(ctrl[0] * yaftl.P)
        assert ok and struct.unpack_from("<I", meta, 4)[0] > 0
        # slot 0 is current when the page after it is empty
        assert not self.vpage(ctrl[0] * yaftl.P + yaftl.CTRL_PAGES)[0]
        return self.vpage(ctrl[0] * yaftl.P)[1]

    def read_lpn(self, lpn: int) -> bytes:
        index_page = self.vpage(yaftl.INDEX_BLOCK * yaftl.P + lpn // yaftl.INDEX_ENTRIES)[1]
        vpn = struct.unpack_from("<I", index_page, 4 * (lpn % yaftl.INDEX_ENTRIES))[0]
        assert vpn != yaftl.EMPTY32
        ok, data, meta = self.vpage(vpn, nc.PageKey.FILESYSTEM, lpn)
        assert ok and struct.unpack_from("<I", meta, 0)[0] == lpn
        return data


def _build(tmp_path: Path, pages: int) -> tuple[nc.FlashWriter, ni.NandImage, yaftl.Layout]:
    img = ni.NandImage(tmp_path / "n.img").__enter__()
    w = nc.FlashWriter(img)
    vsvfl.write_vfl(w)
    data = b"".join(bytes([i % 251]) * ni.PAGE_BYTES for i in range(pages))
    return w, img, yaftl.write_yaftl(w, yaftl.BytesSource(data))


def test_constants_match_the_spec() -> None:
    assert yaftl.TOC_ARRAY_LENGTH == 950
    assert yaftl.TOTAL_PAGES == 1_932_444
    assert yaftl.user_vpn(0) == 20 * 1024
    assert yaftl.user_vpn(1023) == 21 * 1024


def test_layout_counts() -> None:
    lay = yaftl.Layout.for_pages(131072)
    assert (lay.user_blocks, lay.open_pages, lay.index_pages, lay.context_usn) == (129, 128, 64, 131)
    with pytest.raises(yaftl.YaftlError):
        yaftl.Layout.for_pages(yaftl.TOTAL_PAGES + 1)
    with pytest.raises(yaftl.YaftlError):
        yaftl.Layout.for_pages(0)


def test_context_header_and_slot(tmp_path: Path) -> None:
    w, img, lay = _build(tmp_path, 1030)
    try:
        r = _Reader(w)
        hdr = r.context()
        assert hdr[:4] == b"CX01"
        assert struct.unpack_from("<II", hdr, 4) == (3, 1_932_444)
        assert struct.unpack_from("<I", hdr, 0x0C)[0] == 21
        assert struct.unpack_from("<I", hdr, 0x14)[0] == 19
        assert struct.unpack_from("<HHH", hdr, 0x5C) == (950, 1, 2048)
        assert struct.unpack_from("<HH", hdr, 0x66) == (7, 1)
        assert hdr[0x94] == 0x63
        # every slot page is typed 0x20 and shares the context usn
        for k in range(yaftl.CTRL_PAGES):
            ok, _, meta = r.vpage(16 * yaftl.P + k)
            assert ok
            lpn, usn, _, ptype = struct.unpack_from("<IIBB", meta, 0)
            assert (lpn, usn, ptype) == (yaftl.EMPTY32, lay.context_usn, 0x20)
        status = r.vpage(16 * yaftl.P + 5)[1]
        assert status[0] == 0x02 and status[15] == 0x02
        assert status[16] == 0x10 and status[17] == status[18] == 0x02 and status[19] == 0x20
        assert status[20] == 0x01 and status[21] == 0x04 and status[22] == 0xFF
    finally:
        img.__exit__()


def test_user_pages_round_trip_through_index(tmp_path: Path) -> None:
    w, img, _ = _build(tmp_path, 1030)
    try:
        r = _Reader(w)
        for lpn in (0, 1, 1022, 1023, 1029):
            assert r.read_lpn(lpn) == bytes([lpn % 251]) * ni.PAGE_BYTES
    finally:
        img.__exit__()


def test_closed_block_has_btoc_and_open_block_does_not(tmp_path: Path) -> None:
    w, img, _ = _build(tmp_path, 1030)
    try:
        r = _Reader(w)
        ok, btoc, meta = r.vpage(20 * yaftl.P + 1023)
        assert ok
        assert struct.unpack_from("<II", meta, 0) == (yaftl.EMPTY32, 2)
        assert meta[9] == 0x08
        entries = struct.unpack_from("<1024I", btoc, 0)
        assert entries[:1023] == tuple(range(1023)) and entries[1023] == yaftl.EMPTY32
        assert not r.vpage(21 * yaftl.P + 1023)[0]
        # open block 21 holds lpn 1023 to 1029 with usn 3
        ok, _, meta = r.vpage(21 * yaftl.P, nc.PageKey.FILESYSTEM, 1023)
        assert ok and struct.unpack_from("<II", meta, 0) == (1023, 3) and meta[9] == 0x10
        assert not r.vpage(21 * yaftl.P + 7)[0]
    finally:
        img.__exit__()


def test_index_page_entries(tmp_path: Path) -> None:
    w, img, _ = _build(tmp_path, 3)
    try:
        r = _Reader(w)
        ok, page, meta = r.vpage(19 * yaftl.P)
        assert ok and struct.unpack_from("<II", meta, 0) == (0, 1) and meta[9] == 0x04
        entries = struct.unpack_from("<2048I", page, 0)
        assert entries[:3] == (20 * 1024, 20 * 1024 + 1, 20 * 1024 + 2)
        assert set(entries[3:]) == {yaftl.EMPTY32}
    finally:
        img.__exit__()
