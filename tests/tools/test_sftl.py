from __future__ import annotations

import struct
from collections.abc import Sequence
from pathlib import Path

import pytest

from fourscore_tools import ppnimg as pi
from fourscore_tools import sftl


def _block(lba: int, mark: int) -> bytes:
    return struct.pack("<2I", lba, mark) * 512


class _Source:
    def __init__(self, *extents: tuple[int, int]) -> None:
        self._extents = extents

    def extents(self) -> Sequence[tuple[int, int]]:
        return self._extents

    def read(self, lba: int, count: int) -> bytes:
        return b"".join(_block(i, 7) for i in range(lba, lba + count))


EXTENTS = ((0, 5000), (300_000, 30), (sftl.EXPORTED_LBAS - 10, 10))


@pytest.fixture
def image(tmp_path: Path) -> Path:
    path = tmp_path / "n.img"
    with pi.PpnImage(path, writable=True) as img:
        sftl.write_vfl(img)
        assert sftl.write_ftl(img, _Source(*EXTENTS)) == 2
    return path


def _write(img: pi.PpnImage, sb: int, slots: list[tuple[int, int, int, bytes]]) -> None:
    """slots of (kind, weave, lba, content), four to a page, from the start of a superblock."""
    for i in range(0, len(slots), 4):
        part = slots[i:i + 4]
        meta = b"".join(sftl.Meta(kind, 0, weave, lba, 0).pack() for kind, weave, lba, _ in part)
        img.write_page(i // 4 % 4, sb, i // 16, b"".join(s[3] for s in part), meta)


def test_volume_reads_back(image: Path) -> None:
    with pi.PpnImage(image) as img:
        vol = sftl.Volume.mount(img)
        assert (vol.context_sb, vol.replayed, vol.superblocks, vol.exported) == (1, [], 1048, 3_906_250)
        for first, count in EXTENTS:
            for lba in {first, first + count // 2, first + count - 1}:
                assert vol.read(lba) == _block(lba, 7)
        assert vol.read(2_000_000) == bytes(sftl.LBA_BYTES)
        with pytest.raises(sftl.SftlError):
            vol.read(sftl.EXPORTED_LBAS)


def test_boot_and_borrowed_blocks_are_kept_from_the_ftl(image: Path) -> None:
    with pi.PpnImage(image) as img:
        vol = sftl.Volume.mount(img)
        assert vol.banks(0) == ()
        assert vol.banks(1) == (0, 1, 2, 3)
        assert vol.banks(1047) == (3,)
        assert all(vol.usage[s.bank][s.block] == sftl.USE_BORROWED for s in pi.SPARES)


def test_closed_superblock_has_a_summary(image: Path) -> None:
    with pi.PpnImage(image) as img:
        found = sftl.Volume.mount(img).summary(2)
        assert found is not None
        meta, entries = found
        assert (meta.kind, meta.flag, meta.lba) == (sftl.META_SUMMARY, 8, sftl.DATA_LBAS)
        assert entries == [(0, 0, 0, sftl.DATA_LBAS)]


def test_later_writes_and_trims_are_replayed(image: Path) -> None:
    pad = bytes(sftl.LBA_BYTES)
    trim = struct.pack("<3I", 1, 300_000, 5).ljust(sftl.LBA_BYTES, b"\0")
    with pi.PpnImage(image, writable=True) as img:
        weave = sftl.Volume.mount(img).next_weave
        _write(img, 9, [(1, weave, 10, _block(10, 8)), (1, weave + 1, 11, _block(11, 8)),
                        (1, weave + 2, sftl.TOKEN_DELETE, trim), (1, weave + 3, sftl.TOKEN_PAD, pad)])
        # the superblock with the lower number has the newer copy
        _write(img, 8, [(1, weave + 4, 11, _block(11, 9))] + [(1, weave + 5 + i, sftl.TOKEN_PAD, pad) for i in range(3)])
        vol = sftl.Volume.mount(img)
        assert sorted(vol.replayed) == [8, 9]
        assert [vol.read(lba) for lba in (9, 10, 11, 12)] == [_block(9, 7), _block(10, 8), _block(11, 9), _block(12, 7)]
        assert vol.read(300_004) == pad
        assert vol.read(300_005) == _block(300_005, 7)


def test_run_open_during_the_context_is_continued(tmp_path: Path) -> None:
    """a superblock begun before a context keeps what it got afterwards."""
    with pi.PpnImage(tmp_path / "n.img", writable=True) as img:
        sftl.write_vfl(img)
        _write(img, 5, [(1, 100 + i, 40 + i, _block(40 + i, 1)) for i in range(4)]
               + [(1, 500 + i, 44 + i, _block(44 + i, 2)) for i in range(4)])
        array = [(8, 0, 0), (7, 0, 0), (1, 0, 0), (1, 0, 0), (1, 0, 0), (4, 0, 4)] + [(1, 0, 0)] * 1042
        sftl._write_context(img, 1, 200, array, [], [sftl.Run(40, 5 * sftl.SB_LBAS, 4)])
        vol = sftl.Volume.mount(img)
        assert vol.replayed == [5]
        assert vol.read(43) == _block(43, 1)
        assert vol.read(47) == _block(47, 2)


def test_filled_completes_superblocks_without_touching_content() -> None:
    runs = sftl._filled([(0, 100), (103, 10), (5000, 4), (sftl.EXPORTED_LBAS - 1, 1)])
    assert runs[0] == (0, 113)
    assert runs[-1] == (sftl.EXPORTED_LBAS - 1, 1)
    assert sum(count for _, count in runs) == sftl.DATA_LBAS
    assert sftl._filled([]) == []
    for bad in ([(10, 5), (12, 5)], [(sftl.EXPORTED_LBAS, 1)], [(0, 0)]):
        with pytest.raises(sftl.SftlError):
            sftl._filled(bad)
    with pytest.raises(sftl.SftlError):
        sftl._filled([(0, sftl.EXPORTED_LBAS)])


def test_run_map_splits_what_it_replaces() -> None:
    m = sftl.RunMap()
    m.map(sftl.Run(0, 1000, 100))
    m.map(sftl.Run(40, 5000, 10))
    m.unmap(60, 5)
    m.unmap(95, 50)
    assert [m.lookup(i) for i in (0, 39, 40, 49, 50, 59, 60, 64, 65, 94, 95)] == [
        1000, 1039, 5000, 5009, 1050, 1059, None, None, 1065, 1094, None]
    m.map(sftl.Run(0, 9000, 200))
    assert list(m.runs()) == [sftl.Run(0, 9000, 200)]


def test_run_map_agrees_with_a_plain_list() -> None:
    m = sftl.RunMap()
    plain: list[int | None] = [None] * 200
    seed = 1
    for step in range(400):
        seed = seed * 1103515245 + 12345 & 0x7FFFFFFF
        lba, count = seed % 190, 1 + (seed >> 8) % 10
        if step % 3:
            m.map(sftl.Run(lba, 1000 * step, count))
            plain[lba:lba + count] = [1000 * step + i for i in range(count)]
        else:
            m.unmap(lba, count)
            plain[lba:lba + count] = [None] * count
        assert [m.lookup(i) for i in range(200)] == plain


def test_tree_covers_every_block_in_bounded_runs() -> None:
    mapped = [sftl.Run(3 * i, 100 + i, 1) for i in range(1000)]
    nodes = sftl._tree(mapped)
    assert len(nodes) == 16
    total = 0
    for node in nodes:
        words = struct.unpack("<1024I", node)
        if words[0] == 0xFFFFFFFF:
            continue
        assert words[:2] == (total, 0xFFFFFFF0)
        for vba, count in struct.iter_unpack("<2I", node[8:]):
            if vba == 0xFFFFFFFF:
                break
            assert 0 < count <= 0x8000
            total += count
    assert total == sftl.TOTAL_LBAS


def test_blank_and_damaged_images_are_refused(tmp_path: Path) -> None:
    with pi.PpnImage(tmp_path / "n.img", writable=True) as img:
        with pytest.raises(sftl.SftlError, match="vfl"):
            sftl.Volume.mount(img)
        sftl.write_vfl(img)
        with pytest.raises(sftl.SftlError, match="context"):
            sftl.Volume.mount(img)


def test_source_too_large_or_short_is_refused(tmp_path: Path) -> None:
    class Short(_Source):
        def read(self, lba: int, count: int) -> bytes:
            return b""

    with pi.PpnImage(tmp_path / "n.img", writable=True) as img:
        with pytest.raises(sftl.SftlError):
            sftl.write_ftl(img, Short((0, 10)))
        with pytest.raises(sftl.SftlError):
            sftl.write_ftl(img, _Source((0, 1000 * sftl.DATA_LBAS)))
