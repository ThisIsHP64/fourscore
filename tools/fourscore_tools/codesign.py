"""ad-hoc code signature with entitlements for thin 32 bit guest executables.

ios 5 hands a process's entitlements to daemons from the code signature blob the
kernel loaded with the binary, and the emulated kernel's boot-args switch off
signature validation, so an ad-hoc signature (sha1 page hashes, no certificate)
is enough to carry them. the binary must already hold an LC_CODE_SIGNATURE whose
space was reserved by codesign_allocate; this fills that space in place.
"""
from __future__ import annotations

import hashlib
import plistlib
import struct
from pathlib import Path

MH_MAGIC = 0xFEEDFACE
LC_CODE_SIGNATURE = 0x1D
CSMAGIC_EMBEDDED_SIGNATURE = 0xFADE0CC0
CSMAGIC_CODEDIRECTORY = 0xFADE0C02
CSMAGIC_REQUIREMENTS = 0xFADE0C01
CSMAGIC_EMBEDDED_ENTITLEMENTS = 0xFADE7171
CSSLOT_CODEDIRECTORY = 0
CSSLOT_REQUIREMENTS = 2
CSSLOT_ENTITLEMENTS = 5
# the first code directory layout, which every ios 5 kernel parses
CD_VERSION = 0x20001
CD_FLAG_ADHOC = 0x2
CD_HEADER = struct.Struct(">9I4BI")
HASH_SHA1 = 1
HASH_SIZE = 20
PAGE_SHIFT = 12
SPECIAL_SLOTS = CSSLOT_ENTITLEMENTS


class CodeSignError(Exception):
    """raised when the binary is not a thin 32 bit mach-o with room for its signature."""


def _blob(magic: int, payload: bytes) -> bytes:
    return struct.pack(">II", magic, 8 + len(payload)) + payload


def entitlements_blob(entitlements: dict[str, object]) -> bytes:
    return _blob(CSMAGIC_EMBEDDED_ENTITLEMENTS, plistlib.dumps(entitlements, fmt=plistlib.FMT_XML))


def requirements_blob() -> bytes:
    # an empty requirement set: no designated requirement, as ldid writes for ad-hoc signing
    return _blob(CSMAGIC_REQUIREMENTS, struct.pack(">I", 0))


def code_directory(code: bytes, identifier: str, special: dict[int, bytes]) -> bytes:
    ident = identifier.encode("ascii") + b"\0"
    page = 1 << PAGE_SHIFT
    pages = [code[i:i + page] for i in range(0, len(code), page)]
    ident_off = CD_HEADER.size
    hash_off = ident_off + len(ident) + SPECIAL_SLOTS * HASH_SIZE
    slots = b""
    # special slots are stored in reverse order just before the code hashes, slot n at -n
    for n in range(SPECIAL_SLOTS, 0, -1):
        slots += hashlib.sha1(special[n]).digest() if n in special else b"\0" * HASH_SIZE
    code_hashes = b"".join(hashlib.sha1(p).digest() for p in pages)
    length = hash_off + len(code_hashes)
    header = CD_HEADER.pack(CSMAGIC_CODEDIRECTORY, length, CD_VERSION, CD_FLAG_ADHOC, hash_off, ident_off,
                            SPECIAL_SLOTS, len(pages), len(code), HASH_SIZE, HASH_SHA1, 0, PAGE_SHIFT, 0)
    return header + ident + slots + code_hashes


def superblob(blobs: list[tuple[int, bytes]]) -> bytes:
    header_len = 12 + 8 * len(blobs)
    index = b""
    body = b""
    for slot, blob in blobs:
        index += struct.pack(">II", slot, header_len + len(body))
        body += blob
    return struct.pack(">III", CSMAGIC_EMBEDDED_SIGNATURE, header_len + len(body), len(blobs)) + index + body


def signature_space(binary: bytes) -> tuple[int, int]:
    """file offset and size of the space LC_CODE_SIGNATURE reserves."""
    if len(binary) < 28:
        raise CodeSignError("file is too short for a mach-o header")
    magic, _cpu, _sub, _type, ncmds, sizeofcmds, _flags = struct.unpack_from("<7I", binary, 0)
    if magic != MH_MAGIC:
        raise CodeSignError("not a thin 32 bit little endian mach-o")
    off = 28
    end = off + sizeofcmds
    if end > len(binary):
        raise CodeSignError("load commands run past the end of the file")
    for _ in range(ncmds):
        if off + 8 > end:
            raise CodeSignError("truncated load command")
        cmd, size = struct.unpack_from("<II", binary, off)
        if size < 8 or off + size > end:
            raise CodeSignError("malformed load command")
        if cmd == LC_CODE_SIGNATURE:
            dataoff, datasize = struct.unpack_from("<II", binary, off + 8)
            if dataoff + datasize > len(binary):
                raise CodeSignError("signature space lies outside the file")
            return dataoff, datasize
        off += size
    raise CodeSignError("no LC_CODE_SIGNATURE; reserve the space with codesign_allocate first")


def sign(binary: bytes, identifier: str, entitlements: dict[str, object]) -> bytes:
    """returns the binary with an ad-hoc signature carrying the entitlements in its reserved space."""
    dataoff, datasize = signature_space(binary)
    ents = entitlements_blob(entitlements)
    reqs = requirements_blob()
    cd = code_directory(binary[:dataoff], identifier, {CSSLOT_REQUIREMENTS: reqs, CSSLOT_ENTITLEMENTS: ents})
    sig = superblob([(CSSLOT_CODEDIRECTORY, cd), (CSSLOT_REQUIREMENTS, reqs), (CSSLOT_ENTITLEMENTS, ents)])
    if len(sig) > datasize:
        raise CodeSignError(f"signature needs {len(sig)} bytes, only {datasize} are reserved")
    return binary[:dataoff] + sig.ljust(datasize, b"\0") + binary[dataoff + datasize:]


def sign_file(path: Path, identifier: str, entitlements: dict[str, object]) -> None:
    path.write_bytes(sign(path.read_bytes(), identifier, entitlements))
