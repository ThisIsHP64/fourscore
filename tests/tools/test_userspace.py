"""tests for the page table walking user memory reader, run against fake physical memory."""

from __future__ import annotations

import struct

import pytest

from fourscore_tools import kernelps, userspace

TTB = 0x44D1A000
L2_TABLE = 0x44E00400
DATA = 0x45000000


class FakePhysical:
    def __init__(self) -> None:
        self.words: dict[int, int] = {}
        self.blocks: dict[int, bytes] = {}
        self.calls = 0

    def word(self, addr: int, value: int) -> None:
        self.words[addr] = value

    def read(self, addr: int, size: int) -> bytes:
        self.calls += 1
        for base, blob in self.blocks.items():
            if base <= addr and addr + size <= base + len(blob):
                return blob[addr - base:addr - base + size]
        if size == 4 and addr in self.words:
            return struct.pack("<I", self.words[addr])
        return b""


def l1(va: int) -> int:
    return TTB + (va >> 20) * 4


def test_translates_a_section() -> None:
    phys = FakePhysical()
    phys.word(l1(0x2FE45C30), 0x44300000 | 2)
    assert userspace.translate(phys.read, TTB, 0x2FE45C30) == 0x44345C30


def test_translates_a_supersection() -> None:
    phys = FakePhysical()
    phys.word(l1(0x10123456), 0x46000000 | (1 << 18) | 2)
    assert userspace.translate(phys.read, TTB, 0x10123456) == 0x46123456


def test_translates_small_and_large_pages() -> None:
    phys = FakePhysical()
    phys.word(l1(0x00401234), L2_TABLE | 1)
    phys.word(L2_TABLE + 1 * 4, 0x45000000 | 2)
    assert userspace.translate(phys.read, TTB, 0x00401234) == 0x45000234
    phys.word(L2_TABLE + 2 * 4, 0x47100000 | 1)
    assert userspace.translate(phys.read, TTB, 0x00402ABC) == 0x4710 << 16 | 0x2ABC


def test_unmapped_and_kernel_addresses_do_not_translate() -> None:
    phys = FakePhysical()
    phys.word(l1(0x00500000), 0)
    assert userspace.translate(phys.read, TTB, 0x00500000) is None
    # addresses above the 1 GB user window are not covered by the user table
    assert userspace.translate(phys.read, TTB, 0x40001000) is None
    assert userspace.translate(phys.read, TTB, 0x80001000) is None
    # a missing l2 entry is unmapped as well
    phys.word(l1(0x00600000), L2_TABLE | 1)
    assert userspace.translate(phys.read, TTB, 0x00600000) is None


def test_reader_crosses_pages_and_caches() -> None:
    phys = FakePhysical()
    phys.word(l1(0x00401000), L2_TABLE | 1)
    phys.word(L2_TABLE + 1 * 4, DATA | 2)
    phys.word(L2_TABLE + 2 * 4, (DATA + 0x5000) | 2)
    phys.blocks[DATA] = bytes([1]) * 0x1000
    phys.blocks[DATA + 0x5000] = bytes([2]) * 0x1000
    read = userspace.make_user_reader(phys.read, TTB)
    # the read spans two virtual pages that live in unrelated physical pages
    assert read(0x00401FFE, 4) == bytes([1, 1, 2, 2])
    calls = phys.calls
    assert read(0x00401FFE, 4) == bytes([1, 1, 2, 2])
    assert phys.calls == calls


def test_reader_returns_what_precedes_an_unmapped_page() -> None:
    phys = FakePhysical()
    phys.word(l1(0x00401000), L2_TABLE | 1)
    phys.word(L2_TABLE + 1 * 4, DATA | 2)
    phys.blocks[DATA] = bytes([7]) * 0x1000
    read = userspace.make_user_reader(phys.read, TTB)
    assert read(0x00401FFC, 8) == bytes([7]) * 4
    assert read(0x00900000, 4) == b""


def kernel_memory(task: int, vm_map: int, pmap: int, ttb: int) -> dict[int, bytes]:
    return {
        task + userspace.TASK_MAP: struct.pack("<I", vm_map),
        vm_map + userspace.MAP_PMAP: struct.pack("<I", pmap),
        pmap + userspace.PMAP_TTB: struct.pack("<I", ttb),
    }


def test_task_ttb_follows_the_chain() -> None:
    # a table that is 4 KB but not 8 KB aligned is valid
    mem = kernel_memory(0x81000000, 0x81001000, 0x81002000, TTB + 0x1000)
    phys = FakePhysical()
    phys.word(TTB + 0x1000, 0)

    def read(addr: int, size: int) -> bytes:
        return mem.get(addr, b"")[:size]

    assert userspace.task_ttb(read, phys.read, 0x81000000) == TTB + 0x1000


def test_task_ttb_rejects_a_bad_table() -> None:
    # not 4 KB aligned, so the offsets do not belong to this kernel
    mem = kernel_memory(0x81000000, 0x81001000, 0x81002000, TTB + 0x800)
    phys = FakePhysical()
    phys.word(TTB + 0x800, 0)

    def read(addr: int, size: int) -> bytes:
        return mem.get(addr, b"")[:size]

    with pytest.raises(userspace.UserSpaceError):
        userspace.task_ttb(read, phys.read, 0x81000000)
    with pytest.raises(userspace.UserSpaceError):
        userspace.task_ttb(lambda a, s: b"", phys.read, 0x81000000)


def test_describe_user_state_uses_the_user_reader_for_user_memory() -> None:
    thread, state = 0xC0800000, 0xC0900000
    words = [0] * kernelps.USER_STATE_WORDS
    words[13] = 0x2FE00000
    words[15] = 0x3697B004
    kernel = {thread + kernelps.THREAD_USER_STATE: struct.pack("<I", state),
              state: struct.pack(f"<{kernelps.USER_STATE_WORDS}I", *words)}

    def kernel_read(addr: int, size: int) -> bytes:
        return kernel.get(addr, b"")[:size]

    seen: list[int] = []

    def user_read(addr: int, size: int) -> bytes:
        seen.append(addr)
        return b""

    text = kernelps.describe_user_state(kernel_read, thread, user_read, deep=False)
    assert "pc=3697b004" in text
    # the code bytes around pc were asked of the user reader, not the kernel one
    assert 0x3697B004 - 8 - 1 in seen or (0x3697B004 & ~1) - 8 in seen
