"""page level transforms of the a4 nand path: metadata whitening and page aes.

the flash holds what the chip would hold, so the builder applies the same two
transforms the boot chain undoes (docs/nand-a4.md section 2). whitening only
touches the 12 byte logical metadata and is undone in software by iboot. the
page data is aes-128-cbc ciphertext that the cdma filter decrypts on the way in.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from enum import Enum

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from .nandimg import META_LOGICAL_BYTES, PAGE_BYTES, NandImage, PhysChip, virtual_ces

_M32 = 0xFFFFFFFF
# key 1 protects ftl user pages, key 2 everything else (docs section 2.2)
KEY_FILESYSTEM = bytes.fromhex("f65dae950e906c42b254cc58fc78eece")
KEY_META = bytes.fromhex("92a742ab08c969bf006c9412d3cc79a5")


class PageKey(Enum):
    """selects the aes key and what the iv tweak means for the page class."""

    # user data, iv tweak is the logical page number
    FILESYSTEM = 1
    # vfl and ftl bookkeeping, iv tweak is the physical row address
    META = 2


def whitening_table() -> list[int]:
    """256 words from the recurrence iboot embeds, each after 763 steps of its own."""
    val = 0x50F4546A
    table: list[int] = []
    for _ in range(256):
        for _ in range(763):
            val = (0x19660D * val + 0x3C6EF35F) & _M32
        table.append(val)
    return table


_TABLE = whitening_table()


def whiten_meta(meta: bytes, row: int) -> bytes:
    """xors the three logical metadata words with the hash table, as h2fmi does on write.

    the transform is its own inverse, so it also serves as the unwhitening step.
    """
    if len(meta) != META_LOGICAL_BYTES:
        raise ValueError("metadata must be 12 bytes")
    words = struct.unpack("<3I", meta)
    return struct.pack("<3I", *(w ^ _TABLE[(i + row) % 256] for i, w in enumerate(words)))


def page_iv(tweak: int) -> bytes:
    """derives the 16 byte cbc iv from a page tweak (docs section 2.2)."""
    val = tweak & _M32
    words = []
    for _ in range(4):
        val = (val >> 1) ^ (0x80000061 if val & 1 else 0)
        words.append(val)
    return struct.pack("<4I", *words)


def encrypt_page(data: bytes, key: PageKey, tweak: int) -> bytes:
    """aes-128-cbc over a whole page, one chain per page like the cdma filter."""
    if len(data) != PAGE_BYTES:
        raise ValueError("page data must be 8192 bytes")
    raw_key = KEY_FILESYSTEM if key is PageKey.FILESYSTEM else KEY_META
    enc = Cipher(algorithms.AES(raw_key), modes.CBC(page_iv(tweak))).encryptor()
    return enc.update(data) + enc.finalize()


def decrypt_page(data: bytes, key: PageKey, tweak: int) -> bytes:
    if len(data) != PAGE_BYTES:
        raise ValueError("page data must be 8192 bytes")
    raw_key = KEY_FILESYSTEM if key is PageKey.FILESYSTEM else KEY_META
    dec = Cipher(algorithms.AES(raw_key), modes.CBC(page_iv(tweak))).decryptor()
    return dec.update(data) + dec.finalize()


@dataclass
class FlashWriter:
    """writes ftl level pages into a nand image, applying whitening and aes.

    ces are the virtual chip enables in the boot chain's order, so ce n here is
    the same ce n the vfl and yaftl layers address.
    """

    img: NandImage
    whitening: bool = True
    chips_per_bus: int = 2

    def chip(self, ce: int) -> PhysChip:
        return virtual_ces(self.chips_per_bus)[ce]

    def write(self, ce: int, row: int, data: bytes, meta: bytes, key: PageKey,
              tweak: int | None = None) -> None:
        """data is zero or ff padded by the caller to a full page; meta is 12 plain bytes."""
        if len(meta) != META_LOGICAL_BYTES:
            raise ValueError("metadata must be 12 bytes")
        iv_tweak = row if tweak is None else tweak
        cipher = encrypt_page(data, key, iv_tweak)
        stored = whiten_meta(meta, row) if self.whitening else meta
        self.img.write_page(self.chip(ce), row, cipher, stored)

    def read(self, ce: int, row: int, key: PageKey, tweak: int | None = None) -> tuple[bool, bytes, bytes]:
        """returns (programmed, plain page data, plain 12 byte metadata) for a page.

        the two metadata bytes the controller never stores come back as 0xff,
        like the read path in h2fmi.
        """
        programmed, cipher, stored = self.img.read_page(self.chip(ce), row)
        if not programmed:
            return False, b"\xff" * PAGE_BYTES, b"\xff" * META_LOGICAL_BYTES
        iv_tweak = row if tweak is None else tweak
        data = decrypt_page(cipher, key, iv_tweak)
        padded = stored.ljust(META_LOGICAL_BYTES, b"\xff")
        meta = whiten_meta(padded, row) if self.whitening else padded
        return True, data, meta[:10] + b"\xff\xff"
