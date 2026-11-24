"""kernel backtraces of blocked guest threads, read over the gdb stub.

a thread that sleeps inside the kernel (no continuation) keeps its kernel stack, which shows what
it waits for: for example an IOKit user client call sleeping in a command gate. the stack pointer
saved at the switch is not known, so the live frames are rebuilt from the r7 frame chain instead:
every thumb function of this kernel saves r7 and points it at that slot, so a frame record is a pair
(previous r7, return address) and each record names its parent. starting from the records near the
stack top and walking down finds exactly the live chain and ignores stale words below the live sp.

offsets were read off a live guest: thread +0x4b4 holds the address of the thread_kernel_state at the
top of the 16 KB kernel stack (0 for threads that never got one).
"""

from __future__ import annotations

import bisect
import struct
from dataclasses import dataclass

from .kernelps import MemoryReader
from .macho import MachO

THREAD_KSTACK = 0x4B4
KERNEL_STACK_SIZE = 0x4000
PAGE = 0x1000
# the entry frame of a kernel thread sits within this many bytes of the stack top
ENTRY_WINDOW = 0x200


class StackError(RuntimeError):
    """raised when the kernel stack of a thread cannot be read."""


@dataclass(frozen=True)
class Frame:
    slot: int
    ret: int


class KernelSymbols:
    """names kernel addresses with the nearest preceding symbol of the kernelcache.

    the symtab only covers the kernel proper, so an address inside the prelinked kexts is reported
    as such instead of being pinned on an unrelated kernel symbol.
    """

    def __init__(self, kernel: MachO) -> None:
        self._kernel = kernel
        self._symbols = kernel.symbols()
        self._keys = [a for a, _ in self._symbols]
        text = kernel.segment("__TEXT")
        prelink = kernel.segment("__PRELINK_TEXT")
        self._text = (text.vmaddr, text.vmaddr + text.vmsize) if text else (0, 0)
        self._prelink = (prelink.vmaddr, prelink.vmaddr + prelink.vmsize) if prelink else (0, 0)

    def is_code(self, addr: int) -> bool:
        return self._text[0] <= addr < self._text[1] or self._prelink[0] <= addr < self._prelink[1]

    def _code(self, addr: int, size: int) -> bytes:
        """returns code bytes from the kernelcache file, empty when the address is not backed by it."""
        for seg in self._kernel.segments:
            if seg.vmaddr <= addr and addr + size <= seg.vmaddr + seg.filesize:
                start = seg.fileoff + addr - seg.vmaddr
                return self._kernel.blob[start:start + size]
        return b""

    def is_return_address(self, addr: int) -> bool:
        """true when the address is code that directly follows a call instruction.

        this separates real return addresses from function pointers and stale data, a thumb return
        address has bit 0 set and follows a 32 bit bl or blx immediate or a 16 bit blx register,
        an arm one follows bl, blx immediate or blx register.
        """
        if not self.is_code(addr):
            return False
        if addr & 1:
            pc = addr & ~1
            wide, narrow = self._code(pc - 4, 4), self._code(pc - 2, 2)
            if len(wide) == 4:
                first, second = struct.unpack("<HH", wide)
                if first & 0xF800 == 0xF000 and second & 0xC000 == 0xC000 and second & 0x1000 == 0x1000 \
                        or first & 0xF800 == 0xF000 and second & 0xD001 == 0xC000:
                    return True
            return len(narrow) == 2 and int(struct.unpack("<H", narrow)[0]) & 0xFF80 == 0x4780
        word = self._code(addr - 4, 4)
        if len(word) != 4:
            return False
        value = int(struct.unpack("<I", word)[0])
        return (value >> 24) & 0x0F == 0x0B or value & 0x0FFFFFF0 == 0x012FFF30 or value >> 25 == 0x7D

    def name(self, addr: int) -> str:
        if self._prelink[0] <= addr < self._prelink[1]:
            return f"kext+0x{addr - self._prelink[0]:x}"
        i = bisect.bisect_right(self._keys, addr & ~1) - 1
        if i < 0 or not self._text[0] <= addr < self._text[1]:
            return "?"
        sym_addr, sym = self._symbols[i]
        return f"{sym}+0x{(addr & ~1) - sym_addr:x}"


def read_stack(read: MemoryReader, thread_blob: bytes) -> tuple[int, bytes]:
    """returns (base address, contents) of the kernel stack the thread struct points at."""
    (ksp,) = struct.unpack_from("<I", thread_blob, THREAD_KSTACK)
    if not ksp:
        raise StackError("thread has no kernel stack")
    top = (ksp + PAGE - 1) & ~(PAGE - 1)
    base = top - KERNEL_STACK_SIZE
    chunks = []
    for page in range(base, top, PAGE):
        data = read(page, PAGE)
        if len(data) != PAGE:
            raise StackError(f"kernel stack page 0x{page:08x} is unreadable")
        chunks.append(data)
    return base, b"".join(chunks)


def frame_chain(base: int, stack: bytes, symbols: KernelSymbols) -> list[Frame]:
    """rebuilds the live frame records of a stack image, newest (lowest address) first."""
    top = base + len(stack)
    words = struct.unpack(f"<{len(stack) // 4}I", stack)

    def word(addr: int) -> int:
        return int(words[(addr - base) // 4])

    known: set[int] = set()
    frames: list[Frame] = []
    # walking down from the top, a record is live when its previous r7 is a record already found
    # (or, near the top, when it ends the chain); stale words below the live sp never qualify
    for slot in range(top - 8, base - 1, -4):
        prev, ret = word(slot), word(slot + 4)
        if not symbols.is_return_address(ret):
            continue
        in_stack = base <= prev < top and prev % 4 == 0
        ends_chain = slot >= top - ENTRY_WINDOW and not in_stack
        if (in_stack and prev in known) or ends_chain:
            known.add(slot)
            frames.append(Frame(slot, ret))
    frames.sort(key=lambda f: f.slot)
    return frames


def raw_returns(base: int, stack: bytes, symbols: KernelSymbols) -> list[Frame]:
    """every stack word that looks like a return address, lowest address first, stale ones included."""
    words = struct.unpack(f"<{len(stack) // 4}I", stack)
    return [Frame(base + i * 4, w) for i, w in enumerate(words) if symbols.is_return_address(w)]


def format_frames(frames: list[Frame], symbols: KernelSymbols) -> str:
    return "\n".join(f"      0x{f.slot:08x}  0x{f.ret:08x}  {symbols.name(f.ret)}" for f in frames)
