"""lists the guest's bsd processes and their mach threads by walking kernel lists over the gdb stub.

the kernel has no userspace console, so this is the way to see whether springboard, backboardd
and friends exist. the list is the xnu allproc list, newest process first, with proc0
(kernel_task, reached through the kernproc pointer) at its tail. each entry has the
LIST_ENTRY p_list as its first member, so le_prev of an entry is the address of the previous
entry itself. the name offset is not hardcoded: it is found by looking for the kernel_task
string inside proc0, which keeps the walker independent of the exact struct layout.

the thread view needs xnu struct offsets that the kernel has no symbols for. they were read off
the kernel's own code (get_bsdtask_info, thread_tid, assert_wait and thread_block_reason) and
confirmed against a live guest: proc +12 is the task pointer, task +0x28 is the head of the
thread queue, and each thread links to the next one through a word at thread +0x230 that holds
the next thread's base address (not the address of its link) with the task's queue head ending
the ring.
"""

from __future__ import annotations

import struct
from collections.abc import Callable
from dataclasses import dataclass

# address of the kernproc pointer in the 9b208 n90 kernelcache (symtab entry _kernproc)
KERNPROC_ADDR = 0x802F44E8
PROC_LE_PREV = 4
PROC_PID = 8
PROC_TASK = 12
PROC0_NAME = b"kernel_task"
COMM_LEN = 17
# proc structs are a few hundred bytes, the name sits inside the first kilobyte
PROC_SCAN = 0x400
MAX_PROCS = 2048
# every proc except proc0 lives in the kernel heap, above the kernel image and its prelinked kexts
HEAP_START = 0x81000000

# xnu thread and task layout of the 9b208 kernel (see the module docstring)
TASK_THREADS = 0x28
THREAD_WAIT_QUEUE = 0x0C
THREAD_WAIT_EVENT = 0x10
THREAD_STATE = 0x18
THREAD_CONTINUATION = 0x44
THREAD_PARAMETER = 0x48
THREAD_PRIORITY = 0x6C
THREAD_TASK = 0x4CC
THREAD_NEXT = 0x230
THREAD_TID = 0x5D0
THREAD_SIZE = THREAD_TID + 8
MAX_THREADS = 512
# tasks and threads live in the kernel zone map, which starts at the heap base
KERNEL_HEAP_START = 0x80000000

MemoryReader = Callable[[int, int], bytes]


class ProcWalkError(RuntimeError):
    """raised when the proc list cannot be read or looks corrupt."""


@dataclass(frozen=True)
class Proc:
    addr: int
    pid: int
    name: str


def _u32(blob: bytes, off: int) -> int:
    return int(struct.unpack_from("<I", blob, off)[0])


def _read_exact(read: MemoryReader, addr: int, size: int) -> bytes:
    data = read(addr, size)
    if len(data) != size:
        raise ProcWalkError(f"cannot read {size} bytes at 0x{addr:08x}")
    return data


def find_name_offset(proc0: bytes) -> int:
    """returns the offset of p_comm inside a proc struct by locating the kernel_task string."""
    at = proc0.find(PROC0_NAME + b"\0")
    if at < 0:
        raise ProcWalkError("kernel_task name not found in proc0, wrong kernproc address?")
    return at


def _name(blob: bytes, off: int) -> str:
    return blob[off:off + COMM_LEN].split(b"\0", 1)[0].decode("ascii", "replace")


def walk_procs(read: MemoryReader, kernproc_addr: int = KERNPROC_ADDR) -> list[Proc]:
    """returns every process, oldest first (kernel_task first)."""
    proc0_addr = _u32(_read_exact(read, kernproc_addr, 4), 0)
    proc0 = _read_exact(read, proc0_addr, PROC_SCAN)
    name_off = find_name_offset(proc0)
    procs = [Proc(proc0_addr, _u32(proc0, PROC_PID), _name(proc0, name_off))]
    seen = {proc0_addr}
    blob = proc0
    while len(procs) < MAX_PROCS:
        prev = _u32(blob, PROC_LE_PREV)
        # the head of the list points at allproc in kernel data, which is not a proc
        if prev < HEAP_START:
            break
        try:
            blob = _read_exact(read, prev, PROC_SCAN)
        except ProcWalkError:
            break
        if prev in seen:
            break
        if name_off >= len(blob) or not _is_proc(blob, name_off):
            break
        seen.add(prev)
        procs.append(Proc(prev, _u32(blob, PROC_PID), _name(blob, name_off)))
    return procs


def _is_proc(blob: bytes, name_off: int) -> bool:
    """a real entry has a printable, non empty name and a small pid."""
    raw = blob[name_off:name_off + COMM_LEN].split(b"\0", 1)[0]
    return bool(raw) and all(32 <= b < 127 for b in raw) and _u32(blob, PROC_PID) < 100000


def format_procs(procs: list[Proc]) -> str:
    return "\n".join(f"{p.pid:5d}  {p.name:<17s} 0x{p.addr:08x}" for p in procs)


@dataclass(frozen=True)
class Thread:
    addr: int
    tid: int
    state: int
    wait_queue: int
    wait_event: int
    continuation: int
    parameter: int
    priority: int

    @property
    def waiting(self) -> bool:
        """a thread that sleeps in assert_wait has a wait queue, a running or runnable one does not."""
        return self.wait_queue != 0


def _u64(blob: bytes, off: int) -> int:
    return int(struct.unpack_from("<Q", blob, off)[0])


def _thread(addr: int, blob: bytes) -> Thread:
    return Thread(addr, _u64(blob, THREAD_TID), _u32(blob, THREAD_STATE), _u32(blob, THREAD_WAIT_QUEUE),
                  _u64(blob, THREAD_WAIT_EVENT), _u32(blob, THREAD_CONTINUATION),
                  _u32(blob, THREAD_PARAMETER), _u32(blob, THREAD_PRIORITY))


def walk_threads(read: MemoryReader, proc: Proc) -> list[Thread]:
    """returns the threads of one process in task order; stops at the ring head, a bad pointer or a cycle."""
    task = _u32(_read_exact(read, proc.addr + PROC_TASK, 4), 0)
    if task < KERNEL_HEAP_START:
        return []
    head = task + TASK_THREADS
    threads: list[Thread] = []
    seen: set[int] = set()
    cur = _u32(_read_exact(read, head, 4), 0)
    while cur != head and cur >= KERNEL_HEAP_START and cur not in seen and len(threads) < MAX_THREADS:
        blob = read(cur, THREAD_SIZE)
        # every thread points back at its task, anything else means the ring is corrupt
        if len(blob) != THREAD_SIZE or _u32(blob, THREAD_TASK) != task:
            break
        seen.add(cur)
        threads.append(_thread(cur, blob))
        cur = _u32(blob, THREAD_NEXT)
    return threads


def format_threads(threads: list[Thread]) -> str:
    lines = []
    for t in threads:
        wait = f"wq=0x{t.wait_queue:08x} ev=0x{t.wait_event:x}" if t.waiting else "running"
        lines.append(f"      tid 0x{t.tid:x}  pri {t.priority:3d}  state 0x{t.state:x}  {wait}  "
                     f"cont=0x{t.continuation:08x} arg=0x{t.parameter:08x}")
    return "\n".join(lines)


def diff_procs(old: dict[int, Proc], new: dict[int, Proc]) -> list[tuple[str, Proc]]:
    """returns ("start" | "exit", proc) events between two snapshots keyed by pid, starts first."""
    # a recycled pid with a different struct address is a different process, so compare addresses too
    events = [("start", p) for pid, p in sorted(new.items()) if pid not in old or old[pid].addr != p.addr]
    events += [("exit", p) for pid, p in sorted(old.items()) if pid not in new or new[pid].addr != p.addr]
    return events


# the kernel's exit1 (symtab neighbour _ctl_name_by_id+0x305a, found by the store that sets P_LEXIT in p_lflag):
# at this instruction r4 is the proc and r6 the wait status the process exits with
EXIT1_ADDR = 0x8019EA4A
SIGNAL_NAMES = {1: "SIGHUP", 2: "SIGINT", 3: "SIGQUIT", 4: "SIGILL", 5: "SIGTRAP", 6: "SIGABRT", 7: "SIGEMT",
                8: "SIGFPE", 9: "SIGKILL", 10: "SIGBUS", 11: "SIGSEGV", 12: "SIGSYS", 13: "SIGPIPE",
                14: "SIGALRM", 15: "SIGTERM"}


def wait_status_text(status: int) -> str:
    """decodes a bsd wait status: low 7 bits signal (with 0x80 the core flag), bits 15:8 the exit code."""
    sig = status & 0x7F
    if sig:
        core = " (core)" if status & 0x80 else ""
        return f"{SIGNAL_NAMES.get(sig, f'signal {sig}')}{core}"
    return f"exit {(status >> 8) & 0xFF}"


# gdb register numbers of TPIDRPRW in qemu's system-registers.xml, xnu keeps the current thread there; the cpu
# runs in the secure world, so the banked secure copy (275) holds the value and the non secure one (278) is the fallback
TPIDRPRW_REGNUMS = (275, 278)
# thread +0x288 points at the saved user register state: r0-r12, sp, lr, pc, cpsr, fsr, far, exception
THREAD_USER_STATE = 0x288
USER_STATE_WORDS = 20
MAX_FRAMES = 10
FRAME_NAMES = ["r0", "r1", "r2", "r3", "r4", "r5", "r6", "r7", "r8", "r9", "r10", "r11", "r12", "sp", "lr", "pc",
               "cpsr", "fsr", "far", "exc"]


# a crashing thread's stack often holds pointers to the text that explains the crash (an uncaught exception
# reason, a failed assertion), so the words above sp are checked for pointers to printable strings
STACK_SCAN_WORDS = 384
MIN_STRING_LEN = 8
STRING_READ = 96
MAX_STRINGS = 24
# a constant CFString is {isa, flags, char pointer, length}
CFSTRING_PTR = 8
CFSTRING_LEN = 12


def _printable_prefix(raw: bytes) -> str:
    end = 0
    while end < len(raw) and 32 <= raw[end] < 127:
        end += 1
    return raw[:end].decode("ascii")


def _read_text(read: MemoryReader, addr: int) -> str:
    """reads a printable ascii run at addr, retrying with a short read when the long one crosses a page."""
    for size in (STRING_READ, 32, 16):
        raw = read(addr, size)
        if raw:
            return _printable_prefix(raw)
    return ""


def _resolve_text(read: MemoryReader, word: int) -> str:
    """returns the printable text a user pointer refers to, directly or through a CFString header, else an empty string."""
    if word < 0x1000 or word & 0x80000000:
        return ""
    text = _read_text(read, word)
    if len(text) < MIN_STRING_LEN:
        head = read(word, 16)
        if len(head) == 16:
            text = _read_text(read, _u32(head, CFSTRING_PTR)) if _u32(head, CFSTRING_PTR) >= 0x1000 else ""
    return text if len(text) >= MIN_STRING_LEN else ""


def scan_stack_strings(read: MemoryReader, sp: int) -> list[str]:
    """returns the distinct strings that stack words point to, directly or through a CFString header."""
    raw = read(sp, STACK_SCAN_WORDS * 4)
    if len(raw) != STACK_SCAN_WORDS * 4:
        return []
    found: list[str] = []
    for word in struct.unpack(f"<{STACK_SCAN_WORDS}I", raw):
        text = _resolve_text(read, word)
        if text and text not in found:
            found.append(text)
            if len(found) >= MAX_STRINGS:
                break
    return found


# a failed sqlite call leaves its message in a local of some frame far above the abort, so a wider window is read and
# only text that looks like a database or errno message is kept
DEEP_SCAN_WORDS = 2048
SCAN_CHUNK = 0x400
MAX_DEEP_STRINGS = 8
ERROR_KEYWORDS = ("unable to open", "disk i/o", "is locked", "readonly database", "read-only", "disk is full",
                  "no such table", "no such column", "malformed", "constraint failed", "not authorized", "syntax error",
                  "permission denied", "no space left", "i/o error", "not a database", "database or disk")


def scan_error_strings(read: MemoryReader, sp: int, words: int = DEEP_SCAN_WORDS,
                       keywords: tuple[str, ...] = ERROR_KEYWORDS) -> list[str]:
    """returns distinct strings pointed to from a wide stack window that contain one of the keywords.

    the window is read in chunks because the top of a stack ends on an unmapped page, which would fail a single read.
    """
    found: list[str] = []
    offset = 0
    while offset < words * 4 and len(found) < MAX_DEEP_STRINGS:
        raw = _read_shrinking(read, sp + offset, min(SCAN_CHUNK, words * 4 - offset))
        if not raw:
            break
        for (word,) in struct.iter_unpack("<I", raw):
            text = _resolve_text(read, word)
            if text and text not in found and any(key in text.lower() for key in keywords):
                found.append(text)
        offset += len(raw)
    return found


def _read_shrinking(read: MemoryReader, addr: int, size: int) -> bytes:
    """reads up to size bytes (whole words only), halving the request until it fits in mapped memory."""
    while size >= 4:
        raw = read(addr, size)
        if len(raw) >= 4:
            return raw[:len(raw) & ~3]
        size //= 2
    return b""


def describe_user_state(kernel_read: MemoryReader, thread_addr: int, user_read: MemoryReader | None = None,
                        deep: bool = True) -> str:
    """formats the saved user registers of a thread and walks its r7 frame chain for return addresses.

    kernel_read fetches the thread and its saved state, user_read the user stack and code. they are the same reader
    for the running thread, a sleeping process needs a page table walking reader for its own address space. deep
    adds the wide sqlite message scan, which is slow on a reader that costs round trips.
    """
    read = user_read or kernel_read
    ptr = _u32(_read_exact(kernel_read, thread_addr + THREAD_USER_STATE, 4), 0)
    state = kernel_read(ptr, USER_STATE_WORDS * 4)
    if len(state) != USER_STATE_WORDS * 4:
        return "user state unreadable"
    words = struct.unpack(f"<{USER_STATE_WORDS}I", state)
    regs = " ".join(f"{n}={words[i]:08x}" for i, n in enumerate(FRAME_NAMES) if i in (0, 1, 2, 3, 7, 13, 14, 15, 16, 17, 18))
    frames = []
    fp = words[7]
    for _ in range(MAX_FRAMES):
        pair = read(fp, 8)
        if fp & 3 or len(pair) != 8:
            break
        fp, ret = struct.unpack("<II", pair)
        frames.append(f"{ret:08x}")
    # the code bytes around pc show whether the guest sees the same instructions as the file on disk
    code = read((words[15] & ~1) - 8, 24)
    text = f"{regs} bt={','.join(frames)} code@pc-8={code.hex()}"
    strings = scan_stack_strings(read, words[13])
    if strings:
        text += " strings=" + " | ".join(strings)
    messages = scan_error_strings(read, words[13]) if deep else []
    if messages:
        text += " sqlite=" + " | ".join(messages)
    return text


class ExitDecoder:
    """names the process that is about to exit, the p_comm offset is learned from proc0 once."""

    def __init__(self, read: MemoryReader, kernproc_addr: int = KERNPROC_ADDR) -> None:
        proc0 = _u32(_read_exact(read, kernproc_addr, 4), 0)
        self.name_off = find_name_offset(_read_exact(read, proc0, PROC_SCAN))

    def describe(self, read: MemoryReader, proc_addr: int, status: int, thread_addr: int | None = None) -> str:
        blob = read(proc_addr, PROC_SCAN)
        if len(blob) != PROC_SCAN:
            return f"proc 0x{proc_addr:08x} unreadable, {wait_status_text(status)}"
        text = f"pid {_u32(blob, PROC_PID)} {_name(blob, self.name_off)} {wait_status_text(status)}"
        # a signal death happens on the faulting thread, so its saved user state is the crash site
        if status & 0x7F and thread_addr is not None:
            text += " " + describe_user_state(read, thread_addr)
        return text
