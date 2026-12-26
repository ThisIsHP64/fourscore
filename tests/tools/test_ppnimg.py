from __future__ import annotations

from pathlib import Path

import pytest

from fourscore_tools import effaceable as ef, ppnimg as pi
from fourscore_tools.nandimg import fletcher16

SALT = bytes(range(12))


def test_geometry_matches_the_emulator() -> None:
    assert pi.IMAGE_BYTES == 17_855_152_128
    assert pi.RECORD_FLAG == 16448


def test_pages_round_trip_and_the_rest_reads_erased(tmp_path: Path) -> None:
    path = tmp_path / "n.img"
    with pi.PpnImage(path, writable=True) as img:
        img.write_page(2, 5, 200, b"\x11" * pi.PAGE_BYTES, b"\x22" * pi.META_BYTES)
        img.write_page(3, 1055, 127, b"\x33" * pi.PAGE_BYTES, b"\x44" * pi.META_BYTES, slc=True)
    with pi.PpnImage(path) as img:
        assert img.read_page(2, 5, 200) == pi.Page(False, b"\x11" * pi.PAGE_BYTES, b"\x22" * pi.META_BYTES)
        assert img.read_page(3, 1055, 127) == pi.Page(True, b"\x33" * pi.PAGE_BYTES, b"\x44" * pi.META_BYTES)
        assert img.read_page(2, 5, 199) is None
    assert path.stat().st_blocks * 512 < 1 << 20


def test_banks_alternate_the_buses_first(tmp_path: Path) -> None:
    path = tmp_path / "n.img"
    with pi.PpnImage(path, writable=True) as img:
        img.write_page(1, 0, 0, b"\x55" * pi.PAGE_BYTES, bytes(pi.META_BYTES))
    with path.open("rb") as f:
        # bank 1 is bus 1, cau 0, which is the third of the four planes in the file
        f.seek(2 * pi.BLOCKS * pi.PAGES * pi.RECORD_BYTES)
        assert f.read(4) == b"\x55" * 4


def test_boot_page_bytes_land_where_the_package_puts_them(tmp_path: Path) -> None:
    raw = bytes(i // 16 for i in range(0x600))
    with pi.PpnImage(tmp_path / "n.img", writable=True) as img:
        img.write_boot_page(0, 0, 0, raw)
        page = img.read_page(0, 0, 0)
        assert page is not None
        assert page.meta == raw[0x400:0x410] + b"\xff" * 48
        assert page.data[:0x5F0] == raw[:0x400] + raw[0x410:]
        assert img.read_boot_page(0, 0, 0) == raw
        assert img.read_boot_page(1, 0, 0) is None


def test_effaceable_unit_lands_in_every_plog_block(tmp_path: Path) -> None:
    unit = ef.build_unit([ef.Locker("BAG1", ef.bag1_locker_data(bytes(16), bytes(range(32))))])
    with pi.PpnImage(tmp_path / "n.img", writable=True) as img:
        pi.write_effaceable_unit(img, unit)
        places = pi.pool_blocks("plog")
        assert len({(p.bank, p.block) for p in places}) == 4
        for place in places:
            raw = img.read_boot_page(place.bank, place.block, pi.EFFACEABLE_PAGE)
            assert raw is not None and raw[:len(unit)] == unit
            assert ef.parse_unit(raw[:ef.UNIT_BYTES])[1]["BAG1"][-32:] == bytes(range(32))
            assert img.read_boot_page(place.bank, place.block, pi.EFFACEABLE_PAGE - 1) is None


def test_bad_addresses_sizes_and_files_are_refused(tmp_path: Path) -> None:
    with pi.PpnImage(tmp_path / "n.img", writable=True) as img:
        for bank, block, page, slc in ((4, 0, 0, False), (0, 1056, 0, False), (0, 0, 256, False), (0, 0, 128, True)):
            with pytest.raises(pi.PpnImageError):
                img.write_page(bank, block, page, bytes(pi.PAGE_BYTES), bytes(pi.META_BYTES), slc)
        with pytest.raises(pi.PpnImageError):
            img.write_page(0, 0, 0, b"", b"")
    (tmp_path / "short").write_bytes(b"x")
    with pytest.raises(pi.PpnImageError), pi.PpnImage(tmp_path / "short"):
        pass


def test_partition_table_parses_back(tmp_path: Path) -> None:
    with pi.PpnImage(tmp_path / "n.img", writable=True) as img:
        pi.write_partition_table(img, SALT)
        copies = [img.read_boot_page(bank, 0, page) for bank in (0, 1) for page in (0, 1)]
        assert img.read_page(2, 0, 0) is None
    raw = pi.build_partition_table(SALT)
    assert copies == [raw] * 4
    table = pi.parse_partition_table(raw)
    assert table.spares == pi.SPARES and len(set(table.spares)) == 16
    assert [e.name for e in table.entries] == ["boot", "plog", "nvrm", "firm", "fsys", "scfg", "diag", "fbbt"]


def test_pools_take_twelve_different_spares() -> None:
    pools = [pi.pool_blocks(name) for name in ("plog", "nvrm", "firm")]
    assert [len(p) for p in pools] == [4, 6, 2]
    assert len({b for p in pools for b in p}) == 12
    # the columns of nvrm are the two chip enables
    assert [b.bank % 2 for b in pools[1]] == [1, 1, 1, 0, 0, 0]
    with pytest.raises(pi.PpnImageError):
        pi.pool_blocks("fsys")


def test_damaged_partition_table_is_refused() -> None:
    raw = pi.build_partition_table(SALT)
    assert fletcher16(raw[0x224:0x24E]).to_bytes(2, "little") == b"\x56\x67"
    for at in (0, 0x230, 0x260, 0x366):
        bad = bytearray(raw)
        bad[at] ^= 1
        with pytest.raises(pi.PpnImageError):
            pi.parse_partition_table(bytes(bad))
