"""tests for the guest process list walker, run against a fake kernel memory."""

from __future__ import annotations

import struct

import pytest

from fourscore_tools import kernelps

KERNPROC = 0x802F44E8
ALLPROC = 0x802F5000
NAME_OFF = 0x1F0


class FakeMemory:
    def __init__(self) -> None:
        self.mem: dict[int, bytes] = {}

    def add_proc(self, addr: int, nxt: int, prev: int, pid: int, name: bytes) -> None:
        blob = bytearray(0x400)
        struct.pack_into("<III", blob, 0, nxt, prev, pid)
        blob[NAME_OFF:NAME_OFF + len(name)] = name
        self.mem[addr] = bytes(blob)

    def read(self, addr: int, size: int) -> bytes:
        for base, blob in self.mem.items():
            if base <= addr < base + len(blob):
                off = addr - base
                return blob[off:off + size] if off + size <= len(blob) else b""
        return b""


def _memory(names: list[tuple[int, bytes]]) -> FakeMemory:
    """builds an allproc list with the entries given oldest first, kernel_task first."""
    mem = FakeMemory()
    addrs = [0x81000000 + i * 0x1000 for i in range(len(names))]
    for i, (pid, name) in enumerate(names):
        # list order is newest first, so le_prev points toward newer entries
        prev = addrs[i + 1] if i + 1 < len(names) else ALLPROC
        nxt = addrs[i - 1] if i else 0
        mem.add_proc(addrs[i], nxt, prev, pid, name)
    mem.mem[KERNPROC] = struct.pack("<I", addrs[0])
    mem.mem[ALLPROC] = bytes(0x400)
    return mem


def test_walks_from_kernel_task_to_the_newest_process() -> None:
    mem = _memory([(0, b"kernel_task"), (1, b"launchd"), (17, b"SpringBoard")])
    procs = kernelps.walk_procs(mem.read, KERNPROC)
    assert [(p.pid, p.name) for p in procs] == [(0, "kernel_task"), (1, "launchd"), (17, "SpringBoard")]


def test_single_process_list() -> None:
    mem = _memory([(0, b"kernel_task")])
    assert [p.name for p in kernelps.walk_procs(mem.read, KERNPROC)] == ["kernel_task"]


def test_wrong_kernproc_address_is_reported() -> None:
    mem = _memory([(0, b"kernel_task")])
    mem.mem[0x81000000] = bytes(0x400)
    with pytest.raises(kernelps.ProcWalkError):
        kernelps.walk_procs(mem.read, KERNPROC)


def test_unreadable_memory_is_reported() -> None:
    with pytest.raises(kernelps.ProcWalkError):
        kernelps.walk_procs(lambda addr, size: b"", KERNPROC)


def test_loop_in_the_list_terminates() -> None:
    mem = _memory([(0, b"kernel_task"), (1, b"launchd")])
    # the newest entry points back at proc0
    blob = bytearray(mem.mem[0x81001000])
    struct.pack_into("<I", blob, 4, 0x81000000)
    mem.mem[0x81001000] = bytes(blob)
    assert len(kernelps.walk_procs(mem.read, KERNPROC)) == 2


def test_format_lists_pid_and_name() -> None:
    text = kernelps.format_procs([kernelps.Proc(0x81000000, 1, "launchd")])
    assert "launchd" in text and "    1" in text


TASK = 0xC0700000
THREAD_BASE = 0xC0800000


def _thread_blob(task: int, nxt: int, tid: int, wq: int, ev: int, cont: int) -> bytes:
    blob = bytearray(kernelps.THREAD_SIZE)
    struct.pack_into("<I", blob, kernelps.THREAD_WAIT_QUEUE, wq)
    struct.pack_into("<Q", blob, kernelps.THREAD_WAIT_EVENT, ev)
    struct.pack_into("<I", blob, kernelps.THREAD_STATE, 2)
    struct.pack_into("<I", blob, kernelps.THREAD_CONTINUATION, cont)
    struct.pack_into("<I", blob, kernelps.THREAD_PRIORITY, 31)
    struct.pack_into("<I", blob, kernelps.THREAD_TASK, task)
    struct.pack_into("<I", blob, kernelps.THREAD_NEXT, nxt)
    struct.pack_into("<Q", blob, kernelps.THREAD_TID, tid)
    return bytes(blob)


def _thread_memory(count: int, task_of_last: int = TASK) -> tuple[FakeMemory, kernelps.Proc]:
    """a process whose task has `count` threads linked in a ring that ends at the task's queue head."""
    mem = FakeMemory()
    head = TASK + kernelps.TASK_THREADS
    addrs = [THREAD_BASE + i * 0x1000 for i in range(count)]
    proc_blob = bytearray(0x400)
    struct.pack_into("<I", proc_blob, kernelps.PROC_TASK, TASK)
    mem.mem[0x81000000] = bytes(proc_blob)
    task_blob = bytearray(0x100)
    struct.pack_into("<I", task_blob, kernelps.TASK_THREADS, addrs[0] if count else head)
    mem.mem[TASK] = bytes(task_blob)
    for i, addr in enumerate(addrs):
        nxt = addrs[i + 1] if i + 1 < count else head
        task = task_of_last if i == count - 1 else TASK
        mem.mem[addr] = _thread_blob(task, nxt, 0x100 + i, 0x81C80F50 if i == 0 else 0, 0x1234 + i,
                                     0x8000F401 if i == 0 else 0)
    return mem, kernelps.Proc(0x81000000, 1, "launchd")


def test_walks_every_thread_of_a_task_in_order() -> None:
    mem, proc = _thread_memory(3)
    threads = kernelps.walk_threads(mem.read, proc)
    assert [t.tid for t in threads] == [0x100, 0x101, 0x102]
    assert [t.addr for t in threads] == [THREAD_BASE, THREAD_BASE + 0x1000, THREAD_BASE + 0x2000]


def test_thread_fields_are_decoded() -> None:
    mem, proc = _thread_memory(2)
    first, second = kernelps.walk_threads(mem.read, proc)
    assert first.waiting and first.wait_queue == 0x81C80F50
    assert first.wait_event == 0x1234 and first.continuation == 0x8000F401
    assert first.priority == 31 and first.state == 2
    assert not second.waiting


def test_task_without_threads_gives_an_empty_list() -> None:
    mem, proc = _thread_memory(0)
    assert kernelps.walk_threads(mem.read, proc) == []


def test_process_without_a_task_gives_an_empty_list() -> None:
    mem, proc = _thread_memory(1)
    mem.mem[0x81000000] = bytes(0x400)
    assert kernelps.walk_threads(mem.read, proc) == []


def test_thread_of_another_task_ends_the_walk() -> None:
    mem, proc = _thread_memory(3, task_of_last=0xC0710000)
    assert [t.tid for t in kernelps.walk_threads(mem.read, proc)] == [0x100, 0x101]


def test_thread_ring_cycle_does_not_loop_forever() -> None:
    mem, proc = _thread_memory(2)
    last = THREAD_BASE + 0x1000
    mem.mem[last] = _thread_blob(TASK, THREAD_BASE, 0x101, 0, 0, 0)
    assert [t.tid for t in kernelps.walk_threads(mem.read, proc)] == [0x100, 0x101]


def test_format_threads_marks_waiting_and_running() -> None:
    mem, proc = _thread_memory(2)
    text = kernelps.format_threads(kernelps.walk_threads(mem.read, proc))
    first, second = text.splitlines()
    assert "wq=0x81c80f50" in first and "cont=0x8000f401" in first
    assert "running" in second


def _procs(*items: tuple[int, int, str]) -> dict[int, kernelps.Proc]:
    return {pid: kernelps.Proc(addr, pid, name) for addr, pid, name in items}


def test_diff_reports_new_and_gone_processes() -> None:
    old = _procs((0x1000, 1, "launchd"), (0x2000, 20, "securityd"))
    new = _procs((0x1000, 1, "launchd"), (0x3000, 21, "assetsd"))
    events = kernelps.diff_procs(old, new)
    assert [(kind, p.pid) for kind, p in events] == [("start", 21), ("exit", 20)]


def test_diff_ignores_unchanged_processes() -> None:
    snap = _procs((0x1000, 1, "launchd"))
    assert kernelps.diff_procs(snap, dict(snap)) == []


def test_diff_treats_a_reused_pid_with_a_new_struct_as_exit_and_start() -> None:
    old = _procs((0x1000, 7, "a"))
    new = _procs((0x2000, 7, "b"))
    assert [(kind, p.name) for kind, p in kernelps.diff_procs(old, new)] == [("start", "b"), ("exit", "a")]


def test_wait_status_decodes_signals_and_exit_codes() -> None:
    assert kernelps.wait_status_text(11) == "SIGSEGV"
    assert kernelps.wait_status_text(6 | 0x80) == "SIGABRT (core)"
    assert kernelps.wait_status_text(1 << 8) == "exit 1"
    assert kernelps.wait_status_text(0) == "exit 0"
    assert kernelps.wait_status_text(40) == "signal 40"


def test_exit_decoder_names_the_exiting_process() -> None:
    mem = _memory([(0, b"kernel_task"), (23, b"securityd")])
    decoder = kernelps.ExitDecoder(mem.read, KERNPROC)
    assert decoder.describe(mem.read, 0x81001000, 11) == "pid 23 securityd SIGSEGV"


def test_exit_decoder_reports_an_unreadable_proc() -> None:
    mem = _memory([(0, b"kernel_task")])
    decoder = kernelps.ExitDecoder(mem.read, KERNPROC)
    assert "unreadable" in decoder.describe(mem.read, 0xDEAD0000, 256)


def _user_state_memory(words: list[int], thread: int = 0xC0800000, state: int = 0xC0800900) -> FakeMemory:
    mem = FakeMemory()
    thread_blob = bytearray(0x400)
    struct.pack_into("<I", thread_blob, kernelps.THREAD_USER_STATE, state)
    mem.mem[thread] = bytes(thread_blob)
    mem.mem[state] = struct.pack(f"<{len(words)}I", *words)
    return mem


def test_user_state_shows_the_fault_and_walks_the_frame_chain() -> None:
    words = [0] * 20
    words[7], words[14], words[15], words[17], words[18] = 0x2FF00100, 0x366AD201, 0x366AD004, 0x807, 0xDEAD0000
    mem = _user_state_memory(words)
    mem.mem[0x2FF00100] = struct.pack("<II", 0x2FF00200, 0x30001001)
    mem.mem[0x2FF00200] = struct.pack("<II", 0, 0x30002001)
    text = kernelps.describe_user_state(mem.read, 0xC0800000)
    assert "pc=366ad004" in text and "lr=366ad201" in text and "far=dead0000" in text
    assert " bt=30001001,30002001 code@pc-8=" in text


def test_user_state_stops_on_an_unreadable_frame_pointer() -> None:
    words = [0] * 20
    words[7] = 0x40000000
    mem = _user_state_memory(words)
    assert " bt= code@pc-8=" in kernelps.describe_user_state(mem.read, 0xC0800000)


def test_exit_decoder_appends_user_state_only_for_signal_deaths() -> None:
    mem = _memory([(0, b"kernel_task"), (23, b"lockdownd")])
    words = [0] * 20
    words[15] = 0x366AD004
    user = _user_state_memory(words)
    mem.mem.update(user.mem)
    decoder = kernelps.ExitDecoder(mem.read, KERNPROC)
    assert "pc=366ad004" in decoder.describe(mem.read, 0x81001000, 11, 0xC0800000)
    assert "pc=" not in decoder.describe(mem.read, 0x81001000, 0, 0xC0800000)


def test_user_state_lists_strings_pointed_to_from_the_stack() -> None:
    words = [0] * 20
    words[13] = 0x2FF00000
    mem = _user_state_memory(words)
    stack = [0] * kernelps.STACK_SCAN_WORDS
    # a direct c string, a cfstring header pointing at another string, a small integer and a kernel pointer
    stack[0], stack[1], stack[2], stack[3] = 0x30000000, 0x30000100, 5, 0xC0001000
    mem.mem[0x2FF00000] = struct.pack(f"<{len(stack)}I", *stack)
    mem.mem[0x30000000] = b"Terminating app due to uncaught exception\0".ljust(kernelps.STRING_READ, b"\0")
    mem.mem[0x30000100] = struct.pack("<IIII", 0x1000, 0x7C8, 0x30000200, 20)
    mem.mem[0x30000200] = b"index 5 beyond bounds\0".ljust(kernelps.STRING_READ, b"\0")
    text = kernelps.describe_user_state(mem.read, 0xC0800000)
    assert "strings=Terminating app due to uncaught exception | index 5 beyond bounds" in text


def test_scan_stack_strings_ignores_short_text_and_unreadable_stack() -> None:
    mem = FakeMemory()
    assert kernelps.scan_stack_strings(mem.read, 0x2FF00000) == []
    stack = [0x30000000] + [0] * (kernelps.STACK_SCAN_WORDS - 1)
    mem.mem[0x2FF00000] = struct.pack(f"<{len(stack)}I", *stack)
    mem.mem[0x30000000] = b"abc\0"
    assert kernelps.scan_stack_strings(mem.read, 0x2FF00000) == []


def _stack_with(mem: FakeMemory, base: int, words: list[int]) -> None:
    mem.mem[base] = struct.pack(f"<{len(words)}I", *words)


def test_scan_error_strings_keeps_only_keyword_text() -> None:
    mem = FakeMemory()
    stack = [0] * 600
    # a direct message, a cfstring pointing at another message, an unrelated string and a small integer
    stack[300], stack[301], stack[302], stack[3] = 0x30000000, 0x30000100, 0x30000300, 7
    _stack_with(mem, 0x2FF00000, stack)
    mem.mem[0x30000000] = b"unable to open database file\0".ljust(kernelps.STRING_READ, b"\0")
    mem.mem[0x30000100] = struct.pack("<IIII", 0x1000, 0x7C8, 0x30000200, 22)
    mem.mem[0x30000200] = b"Disk I/O error occurred\0".ljust(kernelps.STRING_READ, b"\0")
    mem.mem[0x30000300] = b"com.apple.springboard\0".ljust(kernelps.STRING_READ, b"\0")
    found = kernelps.scan_error_strings(mem.read, 0x2FF00000)
    assert found == ["unable to open database file", "Disk I/O error occurred"]


def test_scan_error_strings_reads_past_a_short_chunk_boundary_and_stops_at_unmapped_memory() -> None:
    mem = FakeMemory()
    first = [0] * (kernelps.SCAN_CHUNK // 4)
    second = [0] * (kernelps.SCAN_CHUNK // 4)
    second[5] = 0x30000000
    mem.mem[0x2FF00000] = struct.pack(f"<{len(first)}I", *first)
    mem.mem[0x2FF00000 + kernelps.SCAN_CHUNK] = struct.pack(f"<{len(second)}I", *second)
    mem.mem[0x30000000] = b"database is locked\0".ljust(kernelps.STRING_READ, b"\0")
    # the third chunk is unmapped, which must end the scan without an error
    assert kernelps.scan_error_strings(mem.read, 0x2FF00000) == ["database is locked"]


def test_scan_error_strings_handles_unreadable_stack_and_duplicates() -> None:
    mem = FakeMemory()
    assert kernelps.scan_error_strings(mem.read, 0x2FF00000) == []
    _stack_with(mem, 0x2FF00000, [0x30000000, 0x30000000, 0x30000040] + [0] * 61)
    mem.mem[0x30000000] = b"database is locked\0".ljust(kernelps.STRING_READ, b"\0")
    mem.mem[0x30000040] = b"database is locked\0".ljust(kernelps.STRING_READ, b"\0")
    assert kernelps.scan_error_strings(mem.read, 0x2FF00000) == ["database is locked"]


def test_user_state_adds_sqlite_messages_only_when_present() -> None:
    words = [0] * 20
    words[13] = 0x2FF00000
    mem = _user_state_memory(words)
    assert " sqlite=" not in kernelps.describe_user_state(mem.read, 0xC0800000)
    stack = [0] * kernelps.STACK_SCAN_WORDS
    stack[10] = 0x30000000
    _stack_with(mem, 0x2FF00000, stack)
    mem.mem[0x30000000] = b"database disk image is malformed\0".ljust(kernelps.STRING_READ, b"\0")
    assert " sqlite=database disk image is malformed" in kernelps.describe_user_state(mem.read, 0xC0800000)
