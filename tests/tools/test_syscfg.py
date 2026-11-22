from __future__ import annotations

import struct

import pytest

from fourscore_tools import syscfg


def test_round_trip_default_entries() -> None:
    blob = syscfg.build_syscfg()
    assert blob[:4] == b"gfCS"
    assert struct.unpack_from("<I", blob, 4)[0] == len(blob)
    entries = syscfg.parse_syscfg(blob)
    assert entries["SrNm"].rstrip(b"\0") == b"FOURSCORE001"
    assert entries["WMac"][:6] == bytes.fromhex("02466f757200")
    assert all(len(v) == syscfg.DATA_BYTES for v in entries.values())


def test_tags_are_stored_reversed() -> None:
    blob = syscfg.build_syscfg((("SrNm", b"x"),))
    assert blob[syscfg.HEADER_BYTES:syscfg.HEADER_BYTES + 4] == b"mNrS"


def test_rejects_bad_entries() -> None:
    with pytest.raises(syscfg.SyscfgError):
        syscfg.build_syscfg((("toolong", b""),))
    with pytest.raises(syscfg.SyscfgError):
        syscfg.build_syscfg((("Abcd", b"x" * 17),))
    with pytest.raises(syscfg.SyscfgError):
        syscfg.build_syscfg((("Abcd", b""),) * 500)


def test_parse_rejects_bad_magic() -> None:
    with pytest.raises(syscfg.SyscfgError):
        syscfg.parse_syscfg(b"\x00" * 64)


def test_entry_count_sits_at_offset_0x14_with_entries_from_0x18() -> None:
    blob = syscfg.build_syscfg((("SrNm", b"x"), ("Mod#", b"y")))
    assert struct.unpack_from("<I", blob, 0x14)[0] == 2
    assert blob[0x18:0x1C] == b"mNrS"
    assert blob[0x18 + 20:0x18 + 24] == b"#doM"
