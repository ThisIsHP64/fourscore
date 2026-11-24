"""counts iokit user client calls per process, class and selector over the gdb stub.

every call from userspace that reaches `IOUserClient::externalMethod` carries the user client
object in r0 and the selector in r1. the class name is recovered from the live object: the
vtable slot of `getMetaClass` is the same for every IOKit class, and that function is a tiny
`ldr r0, [pc]; bx lr` stub whose literal is the class's OSMetaClass. the metaclass keeps the
class name as an OSSymbol, whose string pointer is read from the guest. the calling process comes
from the current thread (TPIDRPRW), whose task is matched against the proc list.
"""

from __future__ import annotations

import socket
import time
from collections import Counter
from collections.abc import Callable
from typing import TextIO

from .gdbtrace import LR, RspClient
from .kernelps import MemoryReader, Proc, THREAD_TASK, TPIDRPRW_REGNUMS, _u32, walk_procs

# address of IOUserClient::externalMethod in the 9b208 n90 kernelcache (symtab entry)
EXTERNAL_METHOD_ADDR = 0x80234B50
# vtable slot of getMetaClass counted from the object's vptr (symbol offset 9, minus the two header words)
GET_METACLASS_OFFSET = 7 * 4
# ldr r0, [pc, #0] ; bx lr
GET_METACLASS_STUB = bytes.fromhex("00487047")
# OSMetaClass: vtable, reserved, superClassLink, className, classSize, instanceCount
METACLASS_NAME = 0x0C
# OSSymbol as laid out in this kernel (read off a live guest): vtable, retain count, flags, length, string pointer
OSSTRING_LENGTH = 0x0C
OSSTRING_DATA = 0x10
MAX_CLASS_NAME = 64
# proc +12 is the task, so a task is matched by looking its proc up in a cached map
PROC_TASK = 12

CallKey = tuple[str, str, int]


def class_name(read: MemoryReader, obj: int) -> str:
    """names the IOKit class of a live object, or a placeholder naming the vtable when it cannot be read."""
    vptr_raw = read(obj, 4)
    if len(vptr_raw) != 4:
        return f"obj@{obj:08x}"
    vptr = _u32(vptr_raw, 0)
    slot = read(vptr + GET_METACLASS_OFFSET, 4)
    if len(slot) != 4:
        return f"vtable@{vptr:08x}"
    fn = _u32(slot, 0) & ~1
    stub = read(fn, 8)
    if len(stub) != 8 or stub[:4] != GET_METACLASS_STUB:
        return f"vtable@{vptr:08x}"
    meta = _u32(stub, 4)
    sym_raw = read(meta + METACLASS_NAME, 4)
    if len(sym_raw) != 4:
        return f"vtable@{vptr:08x}"
    sym = _u32(sym_raw, 0)
    head = read(sym, OSSTRING_DATA + 4)
    if len(head) != OSSTRING_DATA + 4:
        return f"vtable@{vptr:08x}"
    length = min(_u32(head, OSSTRING_LENGTH), MAX_CLASS_NAME)
    # the symbol length counts the terminating nul
    text = read(_u32(head, OSSTRING_DATA), length).rstrip(b"\0")
    if not text or not all(32 <= b < 127 for b in text):
        return f"vtable@{vptr:08x}"
    return text.decode("ascii")


class ProcResolver:
    """maps a thread to the name of its process, the proc list is only re-walked on a miss."""

    def __init__(self, read: MemoryReader, kernproc_addr: int) -> None:
        self._read = read
        self._kernproc = kernproc_addr
        self._by_task: dict[int, str] = {}

    def _refresh(self) -> None:
        for proc in walk_procs(self._read, self._kernproc):
            task = self._read(proc.addr + PROC_TASK, 4)
            if len(task) == 4:
                self._by_task[_u32(task, 0)] = _label(proc)

    def name_of_thread(self, thread: int) -> str:
        raw = self._read(thread + THREAD_TASK, 4)
        if len(raw) != 4:
            return "?"
        task = _u32(raw, 0)
        if task not in self._by_task:
            self._refresh()
        return self._by_task.get(task, f"task@{task:08x}")


def _label(proc: Proc) -> str:
    return f"{proc.name}[{proc.pid}]"


class CallTable:
    """counts calls by (process, class, selector)."""

    def __init__(self) -> None:
        self.counts: Counter[CallKey] = Counter()

    def add(self, proc: str, cls: str, selector: int) -> None:
        self.counts[(proc, cls, selector)] += 1

    def format(self) -> str:
        if not self.counts:
            return "no calls seen"
        rows = sorted(self.counts.items(), key=lambda kv: (kv[0][0], kv[0][1], kv[0][2]))
        lines = [f"{n:7d}  {proc:<24s} {cls:<40s} selector {sel}" for (proc, cls, sel), n in rows]
        return "\n".join(lines)


def current_thread(read_register: Callable[[int], int]) -> int | None:
    """returns xnu's current thread pointer (TPIDRPRW), the secure banked copy first."""
    for num in TPIDRPRW_REGNUMS:
        value = read_register(num)
        if value:
            return value
    return None


def run(client: RspClient, kernproc_addr: int, seconds: float, out: TextIO | None = None,
        addr: int = EXTERNAL_METHOD_ADDR) -> CallTable:
    """breaks on externalMethod for the given time, then stops the guest cleanly and detaches."""
    table = CallTable()
    resolver = ProcResolver(client.read_memory, kernproc_addr)
    client.set_breakpoint(addr)
    client.resume()
    deadline = time.monotonic() + seconds
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            client.set_timeout(remaining)
            try:
                client.recv()
            except socket.timeout:
                break
            regs = client.registers()
            thread = current_thread(client.read_register)
            proc = resolver.name_of_thread(thread) if thread is not None else "?"
            cls = class_name(client.read_memory, regs[0])
            table.add(proc, cls, regs[1])
            if out is not None:
                out.write(f"{proc} {cls} selector {regs[1]} lr={regs[LR]:08x}\n")
            client.step_over(addr)
            client.resume()
    finally:
        client.set_timeout(None)
        # the guest is running here (timeout) or stopped; an interrupt only matters in the first case
        client.stop_and_detach(addr)
    return table
