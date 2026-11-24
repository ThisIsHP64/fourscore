"""tests for the user client call counter, run against a fake kernel memory."""

from __future__ import annotations

import struct

from fourscore_tools import kcalls

OBJ = 0xC8000000
VPTR = 0x80700000
STUB = 0x80701000
META = 0x80702000
SYMBOL = 0xC8100000
TEXT = 0xC8200000
CLASS = b"IOMobileFramebufferUserClient"


class FakeMemory:
    def __init__(self) -> None:
        self.mem: dict[int, bytes] = {}

    def put(self, addr: int, data: bytes) -> None:
        self.mem[addr] = data

    def read(self, addr: int, size: int) -> bytes:
        for base, blob in self.mem.items():
            if base <= addr and addr + size <= base + len(blob):
                return blob[addr - base:addr - base + size]
        return b""


def build_object(mem: FakeMemory, name: bytes = CLASS) -> None:
    mem.put(OBJ, struct.pack("<I", VPTR))
    # the getMetaClass slot holds a thumb pointer to the ldr/bx stub
    mem.put(VPTR + kcalls.GET_METACLASS_OFFSET, struct.pack("<I", STUB | 1))
    mem.put(STUB, kcalls.GET_METACLASS_STUB + struct.pack("<I", META))
    mem.put(META + kcalls.METACLASS_NAME, struct.pack("<I", SYMBOL))
    head = struct.pack("<IIIII", 0, 1, 1, len(name) + 1, TEXT)
    mem.put(SYMBOL, head)
    mem.put(TEXT, name + b"\0")


def test_class_name_follows_the_metaclass() -> None:
    mem = FakeMemory()
    build_object(mem)
    assert kcalls.class_name(mem.read, OBJ) == CLASS.decode()


def test_class_name_falls_back_to_the_vtable() -> None:
    mem = FakeMemory()
    build_object(mem)
    # a getMetaClass that is not the expected stub (an override with real code) must not be decoded
    mem.put(STUB, bytes(8))
    assert kcalls.class_name(mem.read, OBJ) == f"vtable@{VPTR:08x}"


def test_class_name_rejects_garbage_text() -> None:
    mem = FakeMemory()
    build_object(mem, b"\x01\x02bad")
    assert kcalls.class_name(mem.read, OBJ) == f"vtable@{VPTR:08x}"


def test_class_name_unreadable_object() -> None:
    assert kcalls.class_name(lambda a, n: b"", OBJ) == f"obj@{OBJ:08x}"


def test_call_table_counts_and_sorts() -> None:
    table = kcalls.CallTable()
    table.add("SpringBoard[16]", "IOSurfaceRootUserClient", 3)
    table.add("SpringBoard[16]", "IOSurfaceRootUserClient", 3)
    table.add("Setup[40]", "IOMobileFramebufferUserClient", 5)
    lines = table.format().splitlines()
    assert len(lines) == 2
    assert lines[0].split()[0] == "1" and "Setup[40]" in lines[0]
    assert lines[1].split()[0] == "2" and "selector 3" in lines[1]


def test_empty_table_text() -> None:
    assert kcalls.CallTable().format() == "no calls seen"


def test_current_thread_prefers_the_secure_copy() -> None:
    values = {275: 0, 278: 0xC0001000}
    assert kcalls.current_thread(lambda n: values[n]) == 0xC0001000
    values[275] = 0xC0002000
    assert kcalls.current_thread(lambda n: values[n]) == 0xC0002000
    assert kcalls.current_thread(lambda n: 0) is None
