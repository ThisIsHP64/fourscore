"""reads the user memory of any guest process by walking its page tables over physical memory.

the gdb stub translates virtual addresses through the mmu state of the cpu that is stopped, so only the process that
happens to run can be read. a process that sleeps (springboard in its run loop) needs the walk done by hand: the
armv7 short descriptor tables of its pmap are read through qemu's physical memory mode.

the pmap layout was found on a live 9b208 guest by trying every word of task, vm_map and pmap as a table base and
keeping the chain that translates a thread's saved user sp, then confirmed on a second process: task +0x18 is the
vm_map, vm_map +0x2c is the pmap and pmap +0x4 is the physical address of the level 1 table. xnu runs with
ttbcr.n = 2, so the user table covers the low 1 GB only (1024 words, 4 KB aligned: process tables seen at ...f000
as well as ...a000) and everything above lives in the kernel table.
"""

from __future__ import annotations

import struct
from collections.abc import Callable

from .kernelps import MemoryReader

TASK_MAP = 0x18
MAP_PMAP = 0x2C
PMAP_TTB = 0x4
# ttbr0 covers 1 GB of user space, the rest is translated by the kernel table
USER_LIMIT = 0x40000000
PAGE = 0x1000
# physical memory reads of the stub: (physical address, size) -> bytes, empty when the address is not backed
PhysReader = Callable[[int, int], bytes]


class UserSpaceError(RuntimeError):
    """raised when the page table root of a task cannot be found."""


def _word(read_phys: PhysReader, addr: int) -> int | None:
    raw = read_phys(addr, 4)
    return int(struct.unpack("<I", raw)[0]) if len(raw) == 4 else None


def translate(read_phys: PhysReader, ttb: int, va: int) -> int | None:
    """returns the physical address of a user virtual address, None when it is unmapped or not a user address."""
    if va >= USER_LIMIT:
        return None
    desc = _word(read_phys, ttb + (va >> 20) * 4)
    if desc is None:
        return None
    kind = desc & 3
    if kind == 2:
        # bit 18 selects a 16 MB supersection over a 1 MB section
        if desc & (1 << 18):
            return (desc & 0xFF000000) | (va & 0x00FFFFFF)
        return (desc & 0xFFF00000) | (va & 0x000FFFFF)
    if kind != 1:
        return None
    entry = _word(read_phys, (desc & 0xFFFFFC00) + ((va >> 12) & 0xFF) * 4)
    if entry is None:
        return None
    if entry & 3 == 1:
        return (entry & 0xFFFF0000) | (va & 0xFFFF)
    if entry & 2:
        return (entry & 0xFFFFF000) | (va & 0xFFF)
    return None


def make_user_reader(read_phys: PhysReader, ttb: int) -> MemoryReader:
    """returns a reader for the virtual memory of the address space behind ttb.

    like the stub it returns what it could read before the first unmapped page (possibly nothing). whole pages are
    cached, because every physical read costs several stub round trips and a stack scan follows hundreds of pointers
    into the same few pages.
    """
    pages: dict[int, bytes | None] = {}

    def page(va: int) -> bytes | None:
        key = va & ~(PAGE - 1)
        if key not in pages:
            pa = translate(read_phys, ttb, key)
            data = None if pa is None else read_phys(pa & ~(PAGE - 1), PAGE)
            pages[key] = data if data is not None and len(data) == PAGE else None
        return pages[key]

    def read(addr: int, size: int) -> bytes:
        out = b""
        while len(out) < size:
            va = addr + len(out)
            data = page(va)
            if data is None:
                break
            off = va & (PAGE - 1)
            out += data[off:off + size - len(out)]
        return out

    return read


def task_ttb(read: MemoryReader, read_phys: PhysReader, task: int) -> int:
    """follows task -> vm_map -> pmap to the physical address of the user level 1 table."""
    vm_map = _kernel_word(read, task + TASK_MAP, "task map")
    pmap = _kernel_word(read, vm_map + MAP_PMAP, "vm_map pmap")
    ttb = _kernel_word(read, pmap + PMAP_TTB, "pmap table base")
    # the table is 4 KB aligned physical memory, anything else means the offsets do not match this kernel
    if ttb == 0 or ttb & 0xFFF or _word(read_phys, ttb) is None:
        raise UserSpaceError(f"pmap table base 0x{ttb:08x} does not look like a level 1 table")
    return ttb


def _kernel_word(read: MemoryReader, addr: int, what: str) -> int:
    raw = read(addr, 4)
    if len(raw) != 4:
        raise UserSpaceError(f"cannot read {what} at 0x{addr:08x}")
    return int(struct.unpack("<I", raw)[0])
