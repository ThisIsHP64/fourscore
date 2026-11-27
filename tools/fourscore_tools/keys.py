"""firmware key database handling.

the a4 gid key has never been extracted, so the emulated aes engine cannot unwrap
kbags itself. instead we pair each encrypted kbag found in the ipsw with its
published unwrapped iv and key, and the engine answers gid requests from that table.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path, PurePosixPath


class KeyDatabaseError(ValueError):
    """raised when the key database is malformed or missing an entry."""


@dataclass(frozen=True)
class FirmwareKey:
    image: str
    filename: str
    iv: bytes | None
    key: bytes

    @property
    def is_img3(self) -> bool:
        return self.iv is not None


def _hex(value: object, length: int | None, what: str) -> bytes:
    if not isinstance(value, str):
        raise KeyDatabaseError(f"{what} must be a hex string")
    try:
        raw = bytes.fromhex(value)
    except ValueError as exc:
        raise KeyDatabaseError(f"{what} is not valid hex") from exc
    if length is not None and len(raw) != length:
        raise KeyDatabaseError(f"{what} must be {length} bytes, got {len(raw)}")
    return raw


def load(path: Path) -> dict[str, FirmwareKey]:
    """returns keys indexed by firmware filename."""
    doc = json.loads(path.read_text())
    entries = doc.get("keys")
    if not isinstance(entries, list):
        raise KeyDatabaseError("key file has no keys list")
    out: dict[str, FirmwareKey] = {}
    for e in entries:
        image, filename = e.get("image"), e.get("filename")
        if not isinstance(image, str) or not isinstance(filename, str):
            raise KeyDatabaseError("key entry missing image or filename")
        # newer key lists give archive paths and repeat entries; files are matched by bare name
        filename = PurePosixPath(filename).name
        # they also give the rootfs an empty iv instead of leaving it out
        iv = _hex(e["iv"], 16, f"{image} iv") if e.get("iv") else None
        # the rootfs vfdecrypt key is 36 bytes (aes key plus hmac key) and has no iv
        key = _hex(e.get("key"), 32 if iv is not None else None, f"{image} key")
        out[filename] = FirmwareKey(image, filename, iv, key)
    return out
