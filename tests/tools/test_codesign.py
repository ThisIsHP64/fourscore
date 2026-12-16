from __future__ import annotations

import hashlib
import plistlib
import struct
from pathlib import Path

import pytest

from fourscore_tools import codesign, setup

DATAOFF = 0x2000
DATASIZE = 0x1000


def _macho(with_signature: bool = True, datasize: int = DATASIZE) -> bytes:
    cmds = struct.pack("<4I", codesign.LC_CODE_SIGNATURE, 16, DATAOFF, datasize) if with_signature else b""
    header = struct.pack("<7I", codesign.MH_MAGIC, 12, 9, 2, 1 if with_signature else 0, len(cmds), 0)
    body = bytes((i * 7) & 0xFF for i in range(DATAOFF - len(header) - len(cmds)))
    return header + cmds + body + bytes(datasize)


def _blobs(sig: bytes) -> dict[int, bytes]:
    magic, length, count = struct.unpack_from(">III", sig, 0)
    assert magic == codesign.CSMAGIC_EMBEDDED_SIGNATURE
    out = {}
    for i in range(count):
        slot, off = struct.unpack_from(">II", sig, 12 + 8 * i)
        blob_len = struct.unpack_from(">I", sig, off + 4)[0]
        out[slot] = sig[off:off + blob_len]
    assert length <= len(sig)
    return out


def _check_signature(binary: bytes, dataoff: int, datasize: int) -> dict[str, object]:
    """verifies the code directory against the code and returns the entitlements it covers."""
    blobs = _blobs(binary[dataoff:dataoff + datasize])
    cd = blobs[codesign.CSSLOT_CODEDIRECTORY]
    (magic, _length, version, flags, hash_off, _ident_off, n_special, n_code, code_limit, hash_size, hash_type,
     _spare1, page_shift, _spare2) = codesign.CD_HEADER.unpack_from(cd, 0)
    assert magic == codesign.CSMAGIC_CODEDIRECTORY and version == codesign.CD_VERSION
    assert flags == codesign.CD_FLAG_ADHOC and hash_type == codesign.HASH_SHA1 and hash_size == 20
    assert code_limit == dataoff
    page = 1 << page_shift
    for i in range(n_code):
        got = cd[hash_off + 20 * i:hash_off + 20 * (i + 1)]
        assert got == hashlib.sha1(binary[i * page:min((i + 1) * page, code_limit)]).digest()
    assert n_code == -(-code_limit // page)
    for slot in (codesign.CSSLOT_REQUIREMENTS, codesign.CSSLOT_ENTITLEMENTS):
        assert slot <= n_special
        assert cd[hash_off - 20 * slot:hash_off - 20 * (slot - 1)] == hashlib.sha1(blobs[slot]).digest()
    ents = blobs[codesign.CSSLOT_ENTITLEMENTS]
    assert struct.unpack_from(">I", ents, 0)[0] == codesign.CSMAGIC_EMBEDDED_ENTITLEMENTS
    loaded: dict[str, object] = plistlib.loads(ents[8:])
    return loaded


def test_sign_covers_code_and_entitlements() -> None:
    binary = _macho()
    signed = codesign.sign(binary, "net.example.tool", {"com.apple.locationd.simulation": True})
    assert len(signed) == len(binary) and signed[:DATAOFF] == binary[:DATAOFF]
    assert _check_signature(signed, DATAOFF, DATASIZE) == {"com.apple.locationd.simulation": True}
    assert b"net.example.tool\0" in signed[DATAOFF:]


def test_sign_errors() -> None:
    with pytest.raises(codesign.CodeSignError, match="codesign_allocate"):
        codesign.sign(_macho(with_signature=False), "x", {})
    with pytest.raises(codesign.CodeSignError, match="reserved"):
        codesign.sign(_macho(datasize=64), "x", {"a": True})
    with pytest.raises(codesign.CodeSignError, match="mach-o"):
        codesign.sign(b"\xca\xfe\xba\xbe" + bytes(64), "x", {})
    with pytest.raises(codesign.CodeSignError, match="short"):
        codesign.sign(b"\xce\xfa", "x", {})


def test_committed_location_helper_is_signed_for_simulation() -> None:
    """the prebuilt helper setup installs must carry a valid signature with the simulation entitlement."""
    binary = setup.LOCATION_HELPER.read_bytes()
    dataoff, datasize = codesign.signature_space(binary)
    assert _check_signature(binary, dataoff, datasize) == {"com.apple.locationd.simulation": True}
    assert b"CoreLocation.framework/CoreLocation" in binary


def test_helper_source_sits_next_to_the_binary() -> None:
    folder = Path(setup.LOCATION_HELPER).parent
    assert (folder / "fslocate.c").is_file() and (folder / "build.sh").is_file()
