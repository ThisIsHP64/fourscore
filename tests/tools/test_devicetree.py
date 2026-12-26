from __future__ import annotations

import struct

import pytest

from fourscore_tools import devicetree as dt


def _u32(*vals: int) -> bytes:
    return struct.pack(f"<{len(vals)}I", *vals)


def _tree() -> dt.DtNode:
    root = dt.DtNode(props={"name": b"device-tree\x00"})
    arm_io = dt.DtNode(props={"name": b"arm-io\x00", "ranges": _u32(0x0, 0x80000000, 0x40000000)}, parent=root)
    uart = dt.DtNode(
        props={"name": b"uart0\x00", "compatible": b"uart-1,samsung\x00", "reg": _u32(0x2500000, 0x1000), "interrupts": _u32(22)},
        parent=arm_io,
    )
    i2c = dt.DtNode(props={"name": b"i2c0\x00", "reg": _u32(0x3200000, 0x1000)}, parent=arm_io)
    pmu = dt.DtNode(props={"name": b"pmu\x00", "compatible": b"pmu,d1815\x00", "reg": _u32(0x74)}, parent=i2c)
    mem = dt.DtNode(props={"name": b"memory\x00", "reg": _u32(0, 0)}, placeholders={"reg"}, parent=root)
    i2c.children.append(pmu)
    arm_io.children += [uart, i2c]
    root.children += [arm_io, mem]
    return root


def test_serialize_parse_roundtrip() -> None:
    blob = dt.serialize(_tree())
    parsed = dt.parse(blob)
    assert dt.serialize(parsed) == blob
    mem = parsed.find("memory")
    assert mem is not None and mem.placeholders == {"reg"}


def test_paths_and_lookup() -> None:
    root = dt.parse(dt.serialize(_tree()))
    pmu = root.find("/arm-io/i2c0/pmu")
    assert pmu is not None
    assert pmu.path == "/arm-io/i2c0/pmu"
    assert pmu.strings("compatible") == ["pmu,d1815"]


def test_mmio_translated_through_ranges() -> None:
    periphs = {p.path: p for p in dt.peripherals(dt.parse(dt.serialize(_tree())))}
    assert periphs["/arm-io/uart0"].regions == [(0x82500000, 0x1000)]
    assert periphs["/arm-io/uart0"].interrupts == [22]
    assert periphs["/arm-io/i2c0"].regions == [(0x83200000, 0x1000)]
    assert "/arm-io/i2c0/pmu" not in periphs


def test_bus_devices_keep_raw_address() -> None:
    devs = dt.bus_devices(dt.parse(dt.serialize(_tree())))
    assert [(d.bus, d.reg[0], d.path) for d in devs] == [("i2c0", 0x74, "/arm-io/i2c0/pmu")]


def test_truncated_tree_rejected() -> None:
    blob = dt.serialize(_tree())
    with pytest.raises(dt.DeviceTreeError):
        dt.parse(blob[: len(blob) // 2])


def test_markdown_contains_both_tables() -> None:
    md = dt.peripheral_map_markdown(dt.parse(dt.serialize(_tree())))
    assert "| 0x82500000 | 0x1000 | /arm-io/uart0 |" in md
    assert "| i2c0 | 0x74 | /arm-io/i2c0/pmu |" in md


def test_markdown_title_names_the_board() -> None:
    root = _tree()
    root.props.update({"model": b"iPhone5,2\x00", "compatible": b"N42AP\x00iPhone5,2\x00AppleARM\x00"})
    assert dt.peripheral_map_markdown(root).splitlines()[0] == (
        "# peripheral map of iPhone5,2 (N42AP), generated from its device tree")
    assert "unknown board" in dt.peripheral_map_markdown(_tree()).splitlines()[0]


def test_json_keeps_small_integers_numeric() -> None:
    node = dt.DtNode(props={"name": b"fmi\x00", "interrupts": _u32(0x22, 0x23), "compatible": b"fmi,s5l8920x\x00"})
    out = dt.to_json(node)["props"]
    assert out["interrupts"] == ["0x22", "0x23"]
    assert out["compatible"] == "fmi,s5l8920x"
