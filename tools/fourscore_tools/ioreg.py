"""walks the guest's IORegistry over the gdb stub and prints it like ioreg.

the root entry comes from the gRegistryRoot pointer that IORegistryEntry::getRegistryRoot
loads. every entry keeps two OSDictionaries: the registry table (IOName, IOLocation and the
parent and child link arrays of each plane, keyed for example IOServiceChildLinks) and the
property table. the libkern container layouts below were read off a live 9b208 guest:

    OSDictionary  +0x10 entry array (key, value pairs), +0x14 count
    OSArray       +0x10 element array, +0x14 count
    OSString      +0x0c length (counts the nul), +0x10 characters (OSSymbol is the same)
    OSNumber      +0x08 64 bit value, +0x10 size in bits
    OSData        +0x08 bytes, +0x0c length
    OSBoolean     +0x08 value byte

a driver whose start failed is detached from its provider, so an entry that shows up under
its provider in the IOService plane has started.
"""

from __future__ import annotations

import struct
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field

from .kcalls import class_name
from .kernelps import MemoryReader

# the gRegistryRoot pointer of the 9b208 n90 kernelcache (literal of getRegistryRoot at 0x80207848)
REGISTRY_ROOT_PTR = 0x8031A254
ENTRY_REGISTRY_TABLE = 0x0C
ENTRY_PROPERTY_TABLE = 0x10
COLLECTION_ITEMS = 0x10
COLLECTION_COUNT = 0x14
STRING_LENGTH = 0x0C
STRING_DATA = 0x10
NUMBER_VALUE = 0x08
NUMBER_BITS = 0x10
DATA_BYTES = 0x08
DATA_LENGTH = 0x0C
BOOLEAN_VALUE = 0x08
# bounds that keep a corrupt or racing structure from turning into an endless walk
MAX_ITEMS = 1024
MAX_STRING = 512
MAX_DATA = 256
MAX_VALUE_DEPTH = 6
MAX_ENTRY_DEPTH = 64
# aligned blocks never cross a page, so one unmapped page cannot spoil a neighbour
CACHE_LINE = 0x400

Value = str | int | bool | bytes | list["Value"] | dict[str, "Value"]


class CachedReader:
    """serves reads from aligned blocks so a walk costs one stub round trip per block.

    only valid while the guest is stopped, which it is for as long as a gdb client is attached.
    """

    def __init__(self, read: MemoryReader, line: int = CACHE_LINE) -> None:
        self._read = read
        self._line = line
        self._blocks: dict[int, bytes] = {}

    def _block(self, base: int) -> bytes:
        if base not in self._blocks:
            self._blocks[base] = self._read(base, self._line)
        return self._blocks[base]

    def __call__(self, addr: int, size: int) -> bytes:
        out = bytearray()
        pos = addr
        end = addr + size
        while pos < end:
            base = pos - pos % self._line
            block = self._block(base)
            take = min(end, base + self._line) - pos
            chunk = block[pos - base:pos - base + take]
            out += chunk
            if len(chunk) != take:
                # an unreadable page ends the read; callers treat short reads as failure
                break
            pos += take
        return bytes(out)


def _u32(read: MemoryReader, addr: int) -> int | None:
    raw = read(addr, 4)
    return struct.unpack("<I", raw)[0] if len(raw) == 4 else None


def read_string(read: MemoryReader, obj: int) -> str | None:
    """decodes an OSString or OSSymbol, None when it cannot be read."""
    length = _u32(read, obj + STRING_LENGTH)
    data = _u32(read, obj + STRING_DATA)
    if length is None or data is None or length > MAX_STRING:
        return None
    raw = read(data, length)
    if len(raw) != length:
        return None
    return raw.split(b"\0", 1)[0].decode("latin-1")


def _items(read: MemoryReader, obj: int, width: int) -> Iterator[bytes]:
    base = _u32(read, obj + COLLECTION_ITEMS)
    count = _u32(read, obj + COLLECTION_COUNT)
    if base is None or count is None or count > MAX_ITEMS:
        return
    for i in range(count):
        raw = read(base + i * width, width)
        if len(raw) != width:
            return
        yield raw


def read_dictionary(read: MemoryReader, obj: int) -> list[tuple[str, int]]:
    """returns the (key, value object) pairs of an OSDictionary, unreadable keys are skipped."""
    pairs = []
    for raw in _items(read, obj, 8):
        key_obj, value = struct.unpack("<II", raw)
        key = read_string(read, key_obj)
        if key is not None:
            pairs.append((key, value))
    return pairs


def read_array(read: MemoryReader, obj: int) -> list[int]:
    """returns the element objects of an OSArray."""
    return [struct.unpack("<I", raw)[0] for raw in _items(read, obj, 4)]


def decode_value(read: MemoryReader, obj: int, depth: int = 0,
                 name_of: Callable[[MemoryReader, int], str] = class_name) -> Value:
    """converts a libkern container into python values; unknown classes become a <Class@addr> string."""
    cls = name_of(read, obj)
    if cls in ("OSString", "OSSymbol"):
        text = read_string(read, obj)
        return text if text is not None else f"<{cls}@{obj:08x}>"
    if cls == "OSNumber":
        raw = read(obj + NUMBER_VALUE, 8)
        bits = _u32(read, obj + NUMBER_BITS)
        if len(raw) != 8 or bits is None:
            return f"<{cls}@{obj:08x}>"
        value = int(struct.unpack("<Q", raw)[0])
        return value & ((1 << bits) - 1) if 0 < bits < 64 else value
    if cls == "OSBoolean":
        raw = read(obj + BOOLEAN_VALUE, 1)
        return bool(raw[0]) if raw else f"<{cls}@{obj:08x}>"
    if cls == "OSData":
        data = _u32(read, obj + DATA_BYTES)
        length = _u32(read, obj + DATA_LENGTH)
        if data is None or length is None:
            return f"<{cls}@{obj:08x}>"
        return read(data, min(length, MAX_DATA)) if length else b""
    if depth >= MAX_VALUE_DEPTH:
        return f"<{cls}@{obj:08x}>"
    if cls in ("OSArray", "OSOrderedSet", "OSSet"):
        return [decode_value(read, item, depth + 1, name_of) for item in read_array(read, obj)]
    if cls == "OSDictionary":
        return {key: decode_value(read, value, depth + 1, name_of) for key, value in read_dictionary(read, obj)}
    return f"<{cls}@{obj:08x}>"


@dataclass
class Entry:
    addr: int
    cls: str
    name: str
    location: str
    children: list[Entry] = field(default_factory=list)
    properties: dict[str, Value] = field(default_factory=dict)


def _registry_table(read: MemoryReader, entry: int) -> dict[str, int]:
    table = _u32(read, entry + ENTRY_REGISTRY_TABLE)
    return dict(read_dictionary(read, table)) if table is not None else {}


def memoized_class_name() -> Callable[[MemoryReader, int], str]:
    """class_name with a per vtable cache, the metaclass chase costs three reads per object otherwise."""
    by_vtable: dict[int, str] = {}

    def name_of(r: MemoryReader, obj: int) -> str:
        vptr = _u32(r, obj)
        if vptr is None:
            return class_name(r, obj)
        if vptr not in by_vtable:
            by_vtable[vptr] = class_name(r, obj)
        return by_vtable[vptr]

    return name_of


def walk(read: MemoryReader, root: int, plane: str = "IOService", with_properties: bool = False,
         name_of: Callable[[MemoryReader, int], str] | None = None) -> Entry:
    """builds the entry tree of one plane below root; cycles and runaway depth are cut off."""
    seen: set[int] = set()
    if name_of is None:
        name_of = memoized_class_name()
    namer = name_of

    def visit(addr: int, depth: int) -> Entry:
        seen.add(addr)
        table = _registry_table(read, addr)
        name_obj = table.get(f"{plane}Name", table.get("IOName"))
        loc_obj = table.get(f"{plane}Location", table.get("IOLocation"))
        entry = Entry(
            addr=addr,
            cls=namer(read, addr),
            name=(read_string(read, name_obj) if name_obj is not None else None) or "",
            location=(read_string(read, loc_obj) if loc_obj is not None else None) or "",
        )
        if with_properties:
            props = _u32(read, addr + ENTRY_PROPERTY_TABLE)
            if props is not None:
                entry.properties = {k: decode_value(read, v, 0, namer) for k, v in read_dictionary(read, props)}
        links = table.get(f"{plane}ChildLinks")
        if links is not None and depth < MAX_ENTRY_DEPTH:
            for child in read_array(read, links):
                if child not in seen:
                    entry.children.append(visit(child, depth + 1))
        return entry

    return visit(root, 0)


def registry_root(read: MemoryReader, pointer: int = REGISTRY_ROOT_PTR) -> int:
    root = _u32(read, pointer)
    if not root:
        raise RuntimeError(f"gRegistryRoot at {pointer:08x} is unreadable or not set yet")
    return root


def _is_c_string(blob: bytes) -> bool:
    """one printable string with exactly one trailing nul; a short number such as 0x5d is not a string."""
    body = blob[:-1]
    return len(body) >= 2 and blob.endswith(b"\0") and all(32 <= b < 127 for b in body)


def format_value(value: Value, limit: int = 160) -> str:
    if isinstance(value, bytes):
        text = f'<"{value[:-1].decode("ascii")}">' if _is_c_string(value) else f"<{value.hex()}>"
    elif isinstance(value, bool):
        text = "Yes" if value else "No"
    elif isinstance(value, int):
        text = f"{value} (0x{value:x})"
    elif isinstance(value, str):
        text = f'"{value}"'
    elif isinstance(value, list):
        text = "(" + ",".join(format_value(v, limit) for v in value) + ")"
    else:
        text = "{" + ",".join(f'"{k}"={format_value(v, limit)}' for k, v in value.items()) + "}"
    return text if len(text) <= limit else text[:limit - 3] + "..."


def _matches(entry: Entry, needle: str) -> bool:
    needle = needle.lower()
    return needle in entry.cls.lower() or needle in entry.name.lower()


def format_tree(root: Entry, match: str | None = None, show_properties: bool = False) -> str:
    """renders the tree; with match, only matching entries, their ancestors and their subtrees are kept."""
    lines: list[str] = []

    def keep(entry: Entry) -> bool:
        return match is None or _matches(entry, match) or any(keep(c) for c in entry.children)

    def emit(entry: Entry, depth: int, inside: bool) -> None:
        inside = inside or (match is not None and _matches(entry, match))
        if not (inside or keep(entry)):
            return
        loc = f"@{entry.location}" if entry.location else ""
        lines.append(f"{'  ' * depth}+-o {entry.name or entry.cls}{loc}  <class {entry.cls}, {entry.addr:08x}>")
        if show_properties and (match is None or inside):
            for key in sorted(entry.properties):
                lines.append(f"{'  ' * depth}    \"{key}\" = {format_value(entry.properties[key])}")
        for child in entry.children:
            emit(child, depth + 1, inside)

    emit(root, 0, False)
    return "\n".join(lines)
