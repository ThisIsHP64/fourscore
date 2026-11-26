"""tests for the version 3 job files sgx-export writes for the C replay tool: a transfer packet is exported with
its packet address for the replay to decode, the bif registers iOS 5 programs and its full snapshot (session 51)."""

from __future__ import annotations

import struct

import pytest

from fourscore_tools import sgxdraw, sgxdump

PACKET = 0x8481F000
PAGE_DVA = 0x8C000000


def transfer_record(full: bool = True) -> sgxdump.Record:
    packet = struct.pack("<4I", 0x02000028, 0x300, 0x3F800000, 2) + bytes(0x4C0 - 16)
    page = bytes(range(256)) * (sgxdump.PAGE // 256)
    pages = sgxdump.CodePages({PAGE_DVA: (0x4C9F8000, page)}) if full else sgxdump.EMPTY_FULL
    return sgxdump.Record(kind=sgxdump.KIND_TRANSFER, kick=9, packet=PACKET,
                          blocks=(sgxdump.Block(PACKET, 0, 0x418AE000, packet),), full=pages)


def test_transfer_job_header() -> None:
    blob = sgxdraw.export_job(transfer_record())
    magic, version, kind, word_a, cmd = struct.unpack_from("<5I", blob, 0)
    assert (magic, version) == (sgxdraw.JOB_MAGIC, 3)
    assert kind == sgxdraw.JOB_KIND_TRANSFER
    assert word_a == PACKET and cmd == 0
    off = 20 + 16 + 64
    bif = struct.unpack_from("<10I", blob, off)
    assert bif == sgxdraw.BIF_IOS5
    count, dva = struct.unpack_from("<2I", blob, off + 40)
    assert count == 1 and dva == PAGE_DVA
    assert blob[off + 48:off + 48 + 4] == bytes([0, 1, 2, 3])


def test_job_needs_a_snapshot() -> None:
    with pytest.raises(sgxdraw.JobError, match="snapshot"):
        sgxdraw.export_job(transfer_record(full=False))
