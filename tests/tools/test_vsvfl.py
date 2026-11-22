from __future__ import annotations

import struct
from pathlib import Path

import pytest

from fourscore_tools import nandcrypto as nc
from fourscore_tools import nandimg as ni
from fourscore_tools import syscfg
from fourscore_tools import vsvfl


def test_whitening_table_vectors() -> None:
    t = nc.whitening_table()
    assert len(t) == 256
    assert [t[0], t[1], t[2], t[3], t[255]] == [
        0xAC1F1D93, 0x5D7600D0, 0x27056531, 0xB5E15D06, 0xFB86536A]


def test_whiten_is_involution_and_uses_row() -> None:
    meta = bytes(range(12))
    once = nc.whiten_meta(meta, 5)
    assert once != meta
    assert nc.whiten_meta(once, 5) == meta
    assert nc.whiten_meta(meta, 6) != once
    # row 256 wraps to the same table slots as row 0
    assert nc.whiten_meta(meta, 256) == nc.whiten_meta(meta, 0)


def test_iv_vectors() -> None:
    assert nc.page_iv(0) == bytes(16)
    assert struct.unpack("<4I", nc.page_iv(1)) == (0x80000061, 0xC0000051, 0xE0000049, 0xF0000045)


@pytest.mark.parametrize("key", list(nc.PageKey))
def test_page_crypto_round_trip(key: nc.PageKey) -> None:
    data = bytes(i % 251 for i in range(ni.PAGE_BYTES))
    enc = nc.encrypt_page(data, key, 1234)
    assert enc != data
    assert nc.decrypt_page(enc, key, 1234) == data
    assert nc.decrypt_page(enc, key, 1235) != data


def test_virtual_to_physical_examples_from_the_spec() -> None:
    cases = {
        0: (0, 0, 0), 1: (1, 0, 0), 3: (3, 0, 0),
        4: (0, 1, 0), 5: (1, 1, 0), 7: (3, 1, 0),
        8: (0, 0, 1), 1023: (3, 1, 127),
        1024: (0, 2, 0), 1028: (0, 3, 0),
    }
    for vpn, (ce, block, page) in cases.items():
        loc = vsvfl.virtual_to_physical(vpn)
        assert (loc.ce, loc.block, loc.page) == (ce, block, page), vpn
    assert vsvfl.virtual_to_physical(4).row == 128
    assert vsvfl.virtual_to_physical(1023).row == 255
    assert vsvfl.virtual_to_physical(1028).row == 384


def test_virtual_to_physical_rejects_out_of_range() -> None:
    with pytest.raises(ValueError):
        vsvfl.virtual_to_physical(-1)
    with pytest.raises(ValueError):
        vsvfl.virtual_to_physical(vsvfl.PAGES_PER_SUBLK * (ni.BLOCKS_PER_CHIP // 2))


def test_vfl_context_fields_and_checksum() -> None:
    ctx = vsvfl.build_vfl_context()
    assert len(ctx) == vsvfl.CTX_BYTES
    assert struct.unpack_from("<III", ctx, 0) == (1, 0xFFFFFFFE, 2)
    assert struct.unpack_from("<HH", ctx, 0x0C) == (0, 8)
    assert struct.unpack_from("<4H", ctx, 0x68E) == (16, 17, 18, 19)
    assert struct.unpack_from("<HH", ctx, 0x696) == (1900, 1900)
    assert struct.unpack_from("<3H", ctx, 0x69A) == (16, 17, 18)
    assert struct.unpack_from("<I", ctx, 0x6DA)[0] == 0x100014
    assert struct.unpack_from("<I", ctx, 0x7F4)[0] == 2
    pool = struct.unpack_from("<820H", ctx, 0x26)
    assert set(pool) == {0xFFF0}
    c1, c2 = struct.unpack_from("<II", ctx, 0x7F8)
    assert (c1, c2) == vsvfl.vfl_checksums(ctx)


def test_special_page_layout() -> None:
    page = vsvfl.special_page(vsvfl.MAGIC_SIGNATURE, vsvfl.SIGNATURE_PAYLOAD)
    assert page[:16] == b"NANDDRIVERSIGN\0\0"
    assert struct.unpack_from("<I", page, 0x34)[0] == 8
    assert page[0x38:0x40] == bytes.fromhex("3131304306000100")
    # the signature accept test from vfl.c:146
    sig = page[0x38:0x40]
    assert sig[3] == ord("C") and sig[1] <= ord("1") and sig[2] <= ord("1") and sig[4] <= 6


def _read_back(img: ni.NandImage, w: nc.FlashWriter, ce: int, row: int) -> tuple[bytes, bytes]:
    programmed, data, meta = img.read_page(w.chip(ce), row)
    assert programmed
    return nc.decrypt_page(data, nc.PageKey.META, row), meta


def test_write_vfl_places_pages_on_every_ce(tmp_path: Path) -> None:
    with ni.NandImage(tmp_path / "n.img") as img:
        w = nc.FlashWriter(img)
        vsvfl.write_vfl(w)
        special = vsvfl.SPECIAL_BLOCK * ni.PAGES_PER_BLOCK
        sig, sig_meta = _read_back(img, w, 0, special)
        assert sig[:16] == vsvfl.MAGIC_SIGNATURE
        assert nc.whiten_meta(sig_meta + b"\xff\xff", special)[0] == 0xA5
        cfg, _ = _read_back(img, w, 0, special + 2)
        assert cfg[:16] == vsvfl.MAGIC_SYSCFG
        length = struct.unpack_from("<I", cfg, 0x34)[0]
        assert syscfg.parse_syscfg(cfg[0x38:0x38 + length])["Mod#"].rstrip(b"\0") == b"MC603"
        # signature only on ce 0
        assert not img.read_page(w.chip(1), special)[0]
        for ce in range(4):
            bbt, _ = _read_back(img, w, ce, special + 1)
            assert bbt[:16] == vsvfl.MAGIC_BBT
            assert bbt[0x38:0x38 + 519] == b"\xff" * 519
            for copy in range(8):
                row = 16 * ni.PAGES_PER_BLOCK + copy
                ctx, meta = _read_back(img, w, ce, row)
                assert ctx[:vsvfl.CTX_BYTES] == vsvfl.build_vfl_context()
                assert ctx[vsvfl.CTX_BYTES:] == bytes(ni.PAGE_BYTES - vsvfl.CTX_BYTES)
                plain = nc.whiten_meta(meta + b"\xff\xff", row)
                assert struct.unpack_from("<I", plain, 0)[0] == 0xFFFFFFFE
                assert plain[8:10] == bytes([0, 0x80])
            assert not img.read_page(w.chip(ce), 16 * ni.PAGES_PER_BLOCK + 8)[0]
