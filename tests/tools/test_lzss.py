from __future__ import annotations

import struct
import zlib

import pytest

from fourscore_tools import lzss


def _container(body: bytes, plain: bytes) -> bytes:
    hdr = b"complzss" + struct.pack(">IIII", zlib.adler32(plain), len(plain), len(body), 1)
    return hdr + b"\x00" * (lzss.HEADER_SIZE - len(hdr)) + body


def test_literal_roundtrip() -> None:
    data = bytes(range(256)) * 9 + b"tail"
    assert lzss.decompress(lzss.wrap_literals(data)) == data


def test_back_reference_into_ring() -> None:
    # flags 0b011: two literals then one back reference copying 3 bytes from ring start 4078
    body = bytes([0b011]) + b"ab" + bytes([0xEE, 0xF1])
    assert lzss.decompress_raw(body, 5) == b"ababa"


def test_reference_to_initial_spaces() -> None:
    # position 0 of the ring is prefilled with spaces, which xnu relies on
    body = bytes([0b0]) + bytes([0x00, 0x00])
    assert lzss.decompress_raw(body, 3) == b"   "


def test_adler_mismatch_detected() -> None:
    blob = bytearray(lzss.wrap_literals(b"hello world"))
    blob[8] ^= 0xFF
    with pytest.raises(lzss.LzssError, match="adler32"):
        lzss.decompress(bytes(blob))


def test_truncated_payload_detected() -> None:
    blob = lzss.wrap_literals(b"hello world" * 10)
    with pytest.raises(lzss.LzssError):
        lzss.decompress(blob[:-5])


def test_bad_magic() -> None:
    with pytest.raises(lzss.LzssError):
        lzss.parse_header(b"\x00" * 0x200)


def test_header_fields() -> None:
    hdr = lzss.parse_header(_container(b"\x01a", b"a"))
    assert (hdr.uncompressed_size, hdr.compressed_size) == (1, 2)
