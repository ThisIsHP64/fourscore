from __future__ import annotations

import struct
from pathlib import Path

import pytest

from fourscore_tools import nandimg as ni


def _reference_fletcher16(data: bytes) -> int:
    # straight port of iphone-dataprotection's IOFlashPartitionScheme.fletcher16
    sum1 = sum2 = 0xFF
    n = len(data)
    i = 0
    while n:
        t = 20 if n > 20 else n
        n -= t
        for _ in range(t):
            sum1 += data[i]
            sum2 += sum1
            i += 1
        sum1 = (sum1 & 0xFF) + (sum1 >> 8)
        sum2 = (sum2 & 0xFF) + (sum2 >> 8)
    sum1 = (sum1 & 0xFF) + (sum1 >> 8)
    sum2 = (sum2 & 0xFF) + (sum2 >> 8)
    return sum2 << 8 | sum1


@pytest.mark.parametrize("data", [b"", b"\x00" * 42, bytes(range(256)), b"\xff" * 0x10A])
def test_fletcher16_matches_reference(data: bytes) -> None:
    assert ni.fletcher16(data) == _reference_fletcher16(data)


def test_partition_table_layout() -> None:
    parts = [ni.Partition("boot", 0, 1), ni.Partition("firm", 4, 8, ni.PART_FULL_PAGES)]
    t = ni.build_partition_table(parts, generation=3)
    assert len(t) == ni.BOOT_PAGE_BYTES
    assert t[:4] == b"ndrG"
    assert struct.unpack_from("<III", t, 8) == (0, 6, 3)
    cem = t[0x224:0x224 + 44]
    assert struct.unpack_from("<I", cem, 0)[0] == 0xDEADCAFE
    assert struct.unpack_from("<H", cem, 42)[0] == _reference_fletcher16(cem[:42])
    spares = t[0x250:0x250 + 0x10C]
    assert spares[:4] == b"rAps"
    assert struct.unpack_from("<H", spares, 0x10A)[0] == _reference_fletcher16(spares[:0x10A])
    assert t[0x35C:0x360] == b"sbus"
    assert t[0x400:0x404][::-1] == b"boot"
    assert struct.unpack_from("<III", t, 0x414) == (4, 8, ni.PART_FULL_PAGES)
    assert t[0x420:0x424][::-1] == b"none"


def test_default_partitions_avoid_full_pages_flag() -> None:
    # a full pages partition sends iboot down a null meta copy, see nandimg.py
    assert all(not p.flags & ni.PART_FULL_PAGES for p in ni.DEFAULT_PARTITIONS)
    t = ni.build_partition_table(ni.DEFAULT_PARTITIONS)
    for i, p in enumerate(ni.DEFAULT_PARTITIONS):
        off = 0x400 + 16 * i
        assert t[off:off + 4][::-1] == p.name.encode()
        assert struct.unpack_from("<III", t, off + 4) == (p.start_block, p.num_blocks, 0)


def test_default_partitions_cover_what_the_kernel_scheme_needs() -> None:
    # the kernel scheme waits for AppleNANDFactoryBBT (fbbt nub) before it registers the plog nub
    names = [p.name for p in ni.DEFAULT_PARTITIONS]
    assert "fbbt" in names and "plog" in names
    spans = sorted((p.start_block, p.start_block + p.num_blocks) for p in ni.DEFAULT_PARTITIONS)
    assert all(a_end <= b_start for (_, a_end), (b_start, _) in zip(spans, spans[1:]))
    # the vfl keeps the first 16 blocks for the boot area, nothing may spill past it
    assert spans[-1][1] <= 16


def test_partition_name_must_be_four_chars() -> None:
    with pytest.raises(ni.NandImageError):
        ni.build_partition_table([ni.Partition("bootx", 0, 1)])


def test_virtual_ce_order_alternates_buses() -> None:
    assert [(c.bus, c.pin) for c in ni.virtual_ces(2)] == [(0, 0), (1, 0), (0, 1), (1, 1)]
    assert [c.index for c in ni.virtual_ces(2)] == [0, 4, 1, 5]


def test_image_roundtrip_and_erased_pages(tmp_path: Path) -> None:
    chip = ni.PhysChip(1, 1)
    with ni.NandImage(tmp_path / "nand.img") as img:
        img.write_page(chip, 1234, b"hello", b"meta-bytes")
        prog, data, meta = img.read_page(chip, 1234)
        assert prog and data.startswith(b"hello") and data[5:] == b"\xff" * (ni.PAGE_BYTES - 5)
        assert meta == b"meta-bytes"
        prog, _, _ = img.read_page(chip, 1235)
        assert not prog
        prog, _, _ = img.read_page(ni.PhysChip(0, 0), 1234)
        assert not prog
    assert (tmp_path / "nand.img").stat().st_size == ni.image_size()


def test_record_offset_matches_emulator_layout(tmp_path: Path) -> None:
    # the emulator places chip c, row r at (c * PAGES_PER_CHIP + r) * 8208 with the flag first
    path = tmp_path / "nand.img"
    with ni.NandImage(path) as img:
        img.write_boot_page(ni.PhysChip(1, 0), 7, b"X" * 4)
    off = (4 * ni.PAGES_PER_CHIP + 7) * ni.RECORD_BYTES
    with open(path, "rb") as f:
        f.seek(off)
        rec = f.read(16)
    assert rec[0] == ni.FLAG_PROGRAMMED and rec[1:5] == b"XXXX" and rec[5] == 0xFF


def test_rejects_bad_addresses(tmp_path: Path) -> None:
    with ni.NandImage(tmp_path / "n.img") as img:
        with pytest.raises(ni.NandImageError):
            img.write_page(ni.PhysChip(0, 0), ni.PAGES_PER_CHIP, b"")
        with pytest.raises(ni.NandImageError):
            img.write_boot_page(ni.PhysChip(0, 0), 0, b"\x00" * (ni.BOOT_PAGE_BYTES + 1))
        with pytest.raises(ni.NandImageError):
            img.write_page(ni.PhysChip(2, 0), 0, b"")
