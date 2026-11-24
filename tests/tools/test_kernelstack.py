"""tests for kernel stack backtraces, run against a synthetic kernelcache and stack image."""

from __future__ import annotations

import struct

import pytest

from fourscore_tools import kernelps, kernelstack
from fourscore_tools.macho import MachO, Segment

TEXT_VM = 0x80001000
TEXT_OFF = 0x400
TEXT_SIZE = 0x100
STACK_BASE = 0xD0000000
STACK_TOP = STACK_BASE + kernelstack.KERNEL_STACK_SIZE

# offsets into the fake text segment
THUMB_BL = 0x10
THUMB_BLX_REG = 0x20
ARM_BL = 0x30
PLAIN = 0x40


def _kernel() -> MachO:
    """builds a tiny kernelcache with two symbols and code that follows each kind of call."""
    header = struct.pack("<7I", 0xFEEDFACE, 12, 0, 2, 1, 24, 0)
    names = b"\x00_alpha\x00_beta\x00"
    symoff, stroff = 0x100, 0x200
    symtab = struct.pack("<6I", 2, 24, symoff, 2, stroff, len(names))
    blob = bytearray(0x600)
    blob[0:len(header) + len(symtab)] = header + symtab
    # a thumb symbol carries bit 0 in its value, a zero valued entry is skipped
    blob[symoff:symoff + 24] = struct.pack("<IBBHI", 1, 0xF, 1, 0, TEXT_VM | 1) + struct.pack("<IBBHI", 8, 0xF, 1, 0, TEXT_VM + 0x40)
    blob[stroff:stroff + len(names)] = names
    code = bytearray(TEXT_SIZE)
    code[THUMB_BL:THUMB_BL + 4] = struct.pack("<HH", 0xF000, 0xF800)
    code[THUMB_BLX_REG:THUMB_BLX_REG + 2] = struct.pack("<H", 0x47A0)
    code[ARM_BL:ARM_BL + 4] = struct.pack("<I", 0xEB000000)
    code[PLAIN:PLAIN + 4] = struct.pack("<HH", 0x46C0, 0x46C0)
    blob[TEXT_OFF:TEXT_OFF + TEXT_SIZE] = code
    return MachO(12, 2, [Segment("__TEXT", TEXT_VM, TEXT_SIZE, TEXT_OFF, TEXT_SIZE)], bytes(blob))


def test_symbols_are_sorted_and_lose_the_thumb_bit() -> None:
    assert _kernel().symbols() == [(TEXT_VM, "_alpha"), (TEXT_VM + 0x40, "_beta")]


def test_symbols_of_a_kernel_without_a_symtab_are_empty() -> None:
    kernel = MachO(12, 2, [], struct.pack("<7I", 0xFEEDFACE, 12, 0, 2, 0, 0, 0))
    assert kernel.symbols() == []


def test_names_use_the_nearest_preceding_symbol() -> None:
    symbols = kernelstack.KernelSymbols(_kernel())
    assert symbols.name(TEXT_VM + 0x14 + 1) == "_alpha+0x14"
    assert symbols.name(TEXT_VM + 0x42) == "_beta+0x2"
    assert symbols.name(0x90000000) == "?"


def test_return_addresses_follow_a_call_instruction() -> None:
    symbols = kernelstack.KernelSymbols(_kernel())
    assert symbols.is_return_address((TEXT_VM + THUMB_BL + 4) | 1)
    assert symbols.is_return_address((TEXT_VM + THUMB_BLX_REG + 2) | 1)
    assert symbols.is_return_address(TEXT_VM + ARM_BL + 4)
    # a function entry and the instruction after a plain move are not return addresses
    assert not symbols.is_return_address((TEXT_VM + PLAIN + 4) | 1)
    assert not symbols.is_return_address(TEXT_VM | 1)
    assert not symbols.is_return_address(0x1234)


def _stack(records: dict[int, tuple[int, int]]) -> bytes:
    """a zeroed stack image with (previous r7, return address) pairs at the given slots."""
    image = bytearray(kernelstack.KERNEL_STACK_SIZE)
    for slot, (prev, ret) in records.items():
        struct.pack_into("<II", image, slot - STACK_BASE, prev, ret)
    return bytes(image)


def test_frame_chain_follows_parents_and_ignores_stale_records() -> None:
    symbols = kernelstack.KernelSymbols(_kernel())
    ret_a = (TEXT_VM + THUMB_BL + 4) | 1
    ret_b = (TEXT_VM + THUMB_BLX_REG + 2) | 1
    ret_c = TEXT_VM + ARM_BL + 4
    root, child, grandchild = STACK_TOP - 0x20, STACK_TOP - 0x60, STACK_TOP - 0x120
    stack = _stack({
        root: (0, ret_a),
        child: (root, ret_b),
        grandchild: (child, ret_c),
        # stale: a return address whose previous r7 points at nothing live, far from the stack top
        STACK_TOP - 0x800: (0x1234, ret_a),
        # stale: a previous r7 that names a word which is not a record
        STACK_TOP - 0x900: (STACK_TOP - 0x700, ret_a),
    })
    frames = kernelstack.frame_chain(STACK_BASE, stack, symbols)
    assert frames == [kernelstack.Frame(grandchild, ret_c), kernelstack.Frame(child, ret_b), kernelstack.Frame(root, ret_a)]


def test_raw_scan_keeps_stale_words() -> None:
    symbols = kernelstack.KernelSymbols(_kernel())
    ret = (TEXT_VM + THUMB_BL + 4) | 1
    stack = _stack({STACK_TOP - 0x800: (0x1234, ret)})
    assert kernelstack.raw_returns(STACK_BASE, stack, symbols) == [kernelstack.Frame(STACK_TOP - 0x7FC, ret)]


def test_format_names_each_frame() -> None:
    symbols = kernelstack.KernelSymbols(_kernel())
    text = kernelstack.format_frames([kernelstack.Frame(STACK_TOP - 0x20, (TEXT_VM + THUMB_BL + 4) | 1)], symbols)
    assert text.split() == [f"0x{STACK_TOP - 0x20:08x}", f"0x{(TEXT_VM + THUMB_BL + 4) | 1:08x}", "_alpha+0x14"]


def _thread_blob(ksp: int) -> bytes:
    blob = bytearray(kernelps.THREAD_SIZE)
    struct.pack_into("<I", blob, kernelstack.THREAD_KSTACK, ksp)
    return bytes(blob)


def test_read_stack_returns_the_whole_stack() -> None:
    image = bytes(range(256)) * (kernelstack.KERNEL_STACK_SIZE // 256)

    def read(addr: int, size: int) -> bytes:
        if STACK_BASE <= addr and addr + size <= STACK_TOP:
            return image[addr - STACK_BASE:addr - STACK_BASE + size]
        return b""

    base, stack = kernelstack.read_stack(read, _thread_blob(STACK_TOP - 0x50))
    assert base == STACK_BASE
    assert stack == image


def test_read_stack_rejects_a_thread_without_a_stack() -> None:
    with pytest.raises(kernelstack.StackError, match="no kernel stack"):
        kernelstack.read_stack(lambda addr, size: b"", _thread_blob(0))


def test_read_stack_rejects_an_unreadable_page() -> None:
    with pytest.raises(kernelstack.StackError, match="unreadable"):
        kernelstack.read_stack(lambda addr, size: b"", _thread_blob(STACK_TOP - 0x50))
