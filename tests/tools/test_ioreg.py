"""tests for the ioregistry walker, run against a synthetic kernel heap."""

from __future__ import annotations

import struct

import pytest

from fourscore_tools import ioreg
from fourscore_tools.kernelps import MemoryReader


class Heap:
    """a bump allocator over fake kernel memory whose objects carry their class name."""

    def __init__(self) -> None:
        self.mem = bytearray(0x10000)
        self.base = 0x81000000
        self.top = 0x100
        self.classes: dict[int, str] = {}

    def read(self, addr: int, size: int) -> bytes:
        off = addr - self.base
        if off < 0 or off + size > len(self.mem):
            return b""
        return bytes(self.mem[off:off + size])

    def alloc(self, data: bytes, cls: str | None = None) -> int:
        addr = self.base + self.top
        self.mem[self.top:self.top + len(data)] = data
        self.top += (len(data) + 15) & ~15
        if cls is not None:
            self.classes[addr] = cls
        return addr

    def name_of(self, read: MemoryReader, obj: int) -> str:
        return self.classes.get(obj, f"obj@{obj:08x}")

    def string(self, text: str, cls: str = "OSString") -> int:
        chars = self.alloc(text.encode() + b"\0")
        return self.alloc(struct.pack("<5I", 0, 1, 0, len(text) + 1, chars), cls)

    def number(self, value: int, bits: int = 32) -> int:
        return self.alloc(struct.pack("<IIQI", 0, 1, value, bits), "OSNumber")

    def data(self, blob: bytes) -> int:
        return self.alloc(struct.pack("<4I", 0, 1, self.alloc(blob), len(blob)), "OSData")

    def boolean(self, value: bool) -> int:
        return self.alloc(struct.pack("<IIB", 0, 1, int(value)), "OSBoolean")

    def array(self, items: list[int]) -> int:
        body = self.alloc(b"".join(struct.pack("<I", i) for i in items) or b"\0")
        return self.alloc(struct.pack("<6I", 0, 1, 0, 0, body, len(items)), "OSArray")

    def dictionary(self, pairs: dict[str, int]) -> int:
        body = self.alloc(b"".join(struct.pack("<II", self.string(k, "OSSymbol"), v) for k, v in pairs.items())
                          or b"\0")
        return self.alloc(struct.pack("<6I", 0, 1, 0, 0, body, len(pairs)), "OSDictionary")

    def entry(self, cls: str, name: str, children: list[int], props: dict[str, int] | None = None) -> int:
        table = {"IOName": self.string(name, "OSSymbol"), "IOServiceChildLinks": self.array(children)}
        return self.alloc(struct.pack("<5I", 0, 1, 0, self.dictionary(table), self.dictionary(props or {})), cls)


def test_values_decode() -> None:
    heap = Heap()
    nested = heap.dictionary({"n": heap.number(0x1_0000_0005, 32), "b": heap.boolean(True)})
    value = ioreg.decode_value(heap.read, heap.array([heap.string("x"), heap.data(b"\x01\x02"), nested]),
                               name_of=heap.name_of)
    # a 32 bit OSNumber keeps only its low bits
    assert value == ["x", b"\x01\x02", {"n": 5, "b": True}]


def test_unknown_class_is_named_not_decoded() -> None:
    heap = Heap()
    obj = heap.alloc(bytes(16), "IOKitDiagnostics")
    assert ioreg.decode_value(heap.read, obj, name_of=heap.name_of) == f"<IOKitDiagnostics@{obj:08x}>"


def test_walk_and_match_keep_ancestors() -> None:
    heap = Heap()
    sgx_driver = heap.entry("SGXDriver535", "SGXDriver535", [])
    sgx = heap.entry("AppleARMIODevice", "sgx", [sgx_driver], {"compatible": heap.data(b"sgx,s5l8930x\0")})
    clcd = heap.entry("AppleARMIODevice", "clcd", [])
    root = heap.entry("IORegistryEntry", "Root", [heap.entry("AppleARMIO", "arm-io", [clcd, sgx])])
    tree = ioreg.walk(heap.read, root, with_properties=True, name_of=heap.name_of)
    text = ioreg.format_tree(tree, match="sgx", show_properties=True)
    assert "arm-io" in text and "SGXDriver535" in text and "clcd" not in text
    assert '"compatible" = <"sgx,s5l8930x">' in text


def test_walk_stops_on_a_cycle() -> None:
    heap = Heap()
    child = heap.entry("IOService", "child", [])
    root = heap.entry("IORegistryEntry", "Root", [child])
    # point the child back at the root, as a corrupt or racing registry could
    links = heap.array([root])
    table = heap.dictionary({"IOName": heap.string("child", "OSSymbol"), "IOServiceChildLinks": links})
    heap.mem[child - heap.base + 12:child - heap.base + 16] = struct.pack("<I", table)
    tree = ioreg.walk(heap.read, root, name_of=heap.name_of)
    assert [c.name for c in tree.children] == ["child"] and tree.children[0].children == []


def test_cached_reader_batches_and_reports_short_reads() -> None:
    heap = Heap()
    calls: list[tuple[int, int]] = []

    def read(addr: int, size: int) -> bytes:
        calls.append((addr, size))
        return heap.read(addr, size)

    cached = ioreg.CachedReader(read, line=0x100)
    assert cached(heap.base + 0x1f8, 16) == heap.read(heap.base + 0x1f8, 16)
    assert cached(heap.base + 0x100, 4) == heap.read(heap.base + 0x100, 4)
    assert calls == [(heap.base + 0x100, 0x100), (heap.base + 0x200, 0x100)]
    # a read that runs off the mapped end returns only the readable part
    assert len(cached(heap.base + len(heap.mem) - 4, 8)) == 4


def test_format_value_truncates() -> None:
    assert ioreg.format_value("a" * 400, limit=20).endswith("...")
    assert ioreg.format_value(16) == "16 (0x10)"


def test_short_data_is_hex_unless_it_is_one_c_string() -> None:
    assert ioreg.format_value(b"sgx\0") == '<"sgx">'
    # a one byte phandle such as 0x5d must not print as "]"
    assert ioreg.format_value(b"]\0\0\0") == "<5d000000>"
    assert ioreg.format_value(b"a\0b\0") == "<61006200>"


def test_class_names_are_memoized_per_vtable(monkeypatch: pytest.MonkeyPatch) -> None:
    heap = Heap()
    calls: list[int] = []
    vtable = heap.alloc(bytes(8))
    first = heap.alloc(struct.pack("<I", vtable))
    second = heap.alloc(struct.pack("<I", vtable))

    def fake_class_name(read: MemoryReader, obj: int) -> str:
        calls.append(obj)
        return "IOService"

    monkeypatch.setattr(ioreg, "class_name", fake_class_name)
    namer = ioreg.memoized_class_name()
    assert namer(heap.read, first) == namer(heap.read, second) == "IOService"
    assert calls == [first]
