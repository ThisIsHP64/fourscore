"""apple flattened device tree parsing and peripheral map generation.

the device tree is the authoritative list of soc peripherals iboot hands to the
kernel, so the emulator's memory map is derived from it rather than guessed.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import Any, Iterator

PROP_NAME_LEN = 32
# the top bit of a property length marks a placeholder that iboot fills at boot
PLACEHOLDER_FLAG = 0x80000000


class DeviceTreeError(ValueError):
    """raised when the flattened tree is truncated or inconsistent."""


@dataclass
class DtNode:
    props: dict[str, bytes] = field(default_factory=dict)
    placeholders: set[str] = field(default_factory=set)
    children: list[DtNode] = field(default_factory=list)
    parent: DtNode | None = field(default=None, repr=False, compare=False)

    @property
    def name(self) -> str:
        return self.string("name") or "?"

    def string(self, prop: str) -> str | None:
        raw = self.props.get(prop)
        if raw is None:
            return None
        return raw.split(b"\x00", 1)[0].decode("ascii", errors="replace")

    def strings(self, prop: str) -> list[str]:
        raw = self.props.get(prop, b"")
        return [s.decode("ascii", errors="replace") for s in raw.split(b"\x00") if s]

    def u32s(self, prop: str) -> list[int]:
        raw = self.props.get(prop, b"")
        return list(struct.unpack(f"<{len(raw) // 4}I", raw[: len(raw) // 4 * 4]))

    @property
    def path(self) -> str:
        parts: list[str] = []
        node: DtNode | None = self
        while node is not None and node.parent is not None:
            parts.append(node.name)
            node = node.parent
        return "/" + "/".join(reversed(parts))

    def walk(self) -> Iterator[DtNode]:
        yield self
        for child in self.children:
            yield from child.walk()

    def find(self, path: str) -> DtNode | None:
        node: DtNode | None = self
        for part in [p for p in path.split("/") if p]:
            if node is None:
                return None
            node = next((c for c in node.children if c.name == part), None)
        return node


def _parse_node(blob: bytes, off: int, parent: DtNode | None, depth: int) -> tuple[DtNode, int]:
    if depth > 64:
        raise DeviceTreeError("device tree nesting too deep")
    if off + 8 > len(blob):
        raise DeviceTreeError(f"node header truncated at 0x{off:x}")
    nprops, nchildren = struct.unpack_from("<II", blob, off)
    off += 8
    node = DtNode(parent=parent)
    for _ in range(nprops):
        if off + PROP_NAME_LEN + 4 > len(blob):
            raise DeviceTreeError(f"property header truncated at 0x{off:x}")
        name = blob[off : off + PROP_NAME_LEN].split(b"\x00", 1)[0].decode("ascii", errors="replace")
        (raw_len,) = struct.unpack_from("<I", blob, off + PROP_NAME_LEN)
        off += PROP_NAME_LEN + 4
        length = raw_len & ~PLACEHOLDER_FLAG
        if off + length > len(blob):
            raise DeviceTreeError(f"property {name!r} value truncated")
        node.props[name] = blob[off : off + length]
        if raw_len & PLACEHOLDER_FLAG:
            node.placeholders.add(name)
        off += (length + 3) & ~3
    for _ in range(nchildren):
        child, off = _parse_node(blob, off, node, depth + 1)
        node.children.append(child)
    return node, off


def parse(blob: bytes) -> DtNode:
    root, _ = _parse_node(blob, 0, None, 0)
    return root


def serialize(node: DtNode) -> bytes:
    out = struct.pack("<II", len(node.props), len(node.children))
    for name, value in node.props.items():
        flag = PLACEHOLDER_FLAG if name in node.placeholders else 0
        out += name.encode("ascii").ljust(PROP_NAME_LEN, b"\x00")[:PROP_NAME_LEN]
        out += struct.pack("<I", len(value) | flag) + value + b"\x00" * (-len(value) % 4)
    for child in node.children:
        out += serialize(child)
    return out


def translate(node: DtNode, addr: int) -> int:
    """maps a reg address to a cpu physical address through every ancestor's ranges."""
    cur = node.parent
    while cur is not None:
        ranges = cur.u32s("ranges")
        for i in range(0, len(ranges) - 2, 3):
            child_base, parent_base, size = ranges[i : i + 3]
            if child_base <= addr < child_base + size:
                addr = addr - child_base + parent_base
                break
        cur = cur.parent
    return addr


@dataclass(frozen=True)
class Peripheral:
    path: str
    compatible: list[str]
    device_type: str | None
    regions: list[tuple[int, int]]
    interrupts: list[int]
    interrupt_parent: int | None


@dataclass(frozen=True)
class BusDevice:
    """a device addressed on a serial bus (i2c, spi, i2s) rather than in cpu memory."""

    path: str
    bus: str
    compatible: list[str]
    reg: list[int]
    interrupts: list[int]


def _memory_mapped(node: DtNode) -> bool:
    # only children of a node with ranges live in the cpu address space; a reg on a
    # bus child is a bus address (for example an i2c slave address) and must not be translated
    return node.parent is not None and "ranges" in node.parent.props


def peripherals(root: DtNode) -> list[Peripheral]:
    found: list[Peripheral] = []
    for node in root.walk():
        reg = node.u32s("reg")
        if not reg or not _memory_mapped(node):
            continue
        regions = [(translate(node, reg[i]), reg[i + 1]) for i in range(0, len(reg) - 1, 2)]
        parent_irq = node.u32s("interrupt-parent")
        found.append(
            Peripheral(
                node.path,
                node.strings("compatible"),
                node.string("device_type"),
                regions,
                node.u32s("interrupts"),
                parent_irq[0] if parent_irq else None,
            )
        )
    return sorted(found, key=lambda p: p.regions[0][0] if p.regions else 0)


def bus_devices(root: DtNode) -> list[BusDevice]:
    found: list[BusDevice] = []
    for node in root.walk():
        reg = node.u32s("reg")
        if not reg or _memory_mapped(node) or node.parent is None or node.parent.parent is None:
            continue
        found.append(BusDevice(node.path, node.parent.name, node.strings("compatible"), reg, node.u32s("interrupts")))
    return sorted(found, key=lambda d: (d.bus, d.reg[0]))


def _printable(value: bytes) -> bool:
    # strings are nul separated words of two or more characters; this rejects small
    # little endian integers such as 0x22 that would otherwise look like '"'
    text = value.rstrip(b"\x00")
    if not text or not all(32 <= b < 127 or b == 0 for b in text):
        return False
    return all(len(word) >= 2 for word in text.split(b"\x00"))


def to_json(node: DtNode) -> dict[str, Any]:
    props: dict[str, Any] = {}
    for name, value in node.props.items():
        if _printable(value):
            parts = [s.decode("ascii") for s in value.split(b"\x00") if s]
            props[name] = parts[0] if len(parts) == 1 else parts
        elif len(value) % 4 == 0 and 0 < len(value) <= 64:
            props[name] = [f"0x{v:x}" for v in struct.unpack(f"<{len(value) // 4}I", value)]
        else:
            props[name] = value.hex()
    return {
        "props": props,
        "placeholders": sorted(node.placeholders),
        "children": [to_json(c) for c in node.children],
    }


def peripheral_map_markdown(root: DtNode) -> str:
    # the board, for example N42AP, is the most specific compatible of the root
    board = next(iter(root.strings("compatible")), "unknown board")
    lines = [
        f"# peripheral map of {root.string('model') or 'unknown model'} ({board}), generated from its device tree",
        "",
        "| base | size | node | compatible | irqs |",
        "|---|---|---|---|---|",
    ]
    for p in peripherals(root):
        for base, size in p.regions:
            irqs = ",".join(str(i) for i in p.interrupts)
            lines.append(f"| 0x{base:08x} | 0x{size:x} | {p.path} | {' '.join(p.compatible)} | {irqs} |")
    lines += [
        "",
        "## bus devices (reg is a bus address, first word shown)",
        "",
        "| bus | address | node | compatible | irqs |",
        "|---|---|---|---|---|",
    ]
    for d in bus_devices(root):
        irqs = ",".join(str(i) for i in d.interrupts)
        lines.append(f"| {d.bus} | 0x{d.reg[0]:x} | {d.path} | {' '.join(d.compatible)} | {irqs} |")
    return "\n".join(lines) + "\n"
