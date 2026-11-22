"""img3 container parsing, building and decryption.

the a4 boot chain and the kernelcache ship as img3: a 20 byte header followed by
tagged records. payloads are aes-cbc encrypted with a key that is itself wrapped
by the gid key inside a kbag tag, which is why we need published firmware keys.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

IMG3_MAGIC = b"Img3"
HEADER_SIZE = 20
TAG_HEADER_SIZE = 12

# kbag crypt states: production kbags are wrapped with the gid key, development ones with a test key
KBAG_PRODUCTION = 1
KBAG_DEVELOPMENT = 2

_AES_KEY_BITS = {0x80: 128, 0xC0: 192, 0x100: 256}


class Img3Error(ValueError):
    """raised when a blob is not a well formed img3 container."""


def _fourcc(raw: bytes) -> str:
    # fourccs are stored as little endian integers, so the bytes on disk are reversed
    return raw[::-1].decode("ascii", errors="replace")


def _raw_fourcc(name: str) -> bytes:
    if len(name) != 4:
        raise Img3Error(f"fourcc must be 4 characters: {name!r}")
    return name.encode("ascii")[::-1]


@dataclass(frozen=True)
class Kbag:
    crypt_state: int
    key_bits: int
    iv: bytes
    key: bytes

    @property
    def wrapped_hex(self) -> str:
        """iv followed by key as hex, the form used to look up the unwrapped key."""
        return (self.iv + self.key).hex()

    @classmethod
    def parse(cls, data: bytes) -> Kbag:
        if len(data) < 24:
            raise Img3Error("kbag tag too short")
        crypt_state, aes_type = struct.unpack_from("<II", data, 0)
        bits = _AES_KEY_BITS.get(aes_type)
        if bits is None:
            raise Img3Error(f"unknown kbag aes type 0x{aes_type:x}")
        key_len = bits // 8
        if len(data) < 24 + key_len:
            raise Img3Error("kbag tag truncated")
        return cls(crypt_state, bits, data[8:24], data[24 : 24 + key_len])

    def serialize(self) -> bytes:
        aes_type = {v: k for k, v in _AES_KEY_BITS.items()}[self.key_bits]
        return struct.pack("<II", self.crypt_state, aes_type) + self.iv + self.key


@dataclass
class Img3Tag:
    name: str
    data: bytes
    # some tags carry alignment padding beyond their data length; keep it for byte exact rebuilds
    padding: bytes = b""


@dataclass
class Img3:
    ident: str
    tags: list[Img3Tag] = field(default_factory=list)

    @classmethod
    def parse(cls, blob: bytes) -> Img3:
        if len(blob) < HEADER_SIZE or blob[0:4][::-1] != IMG3_MAGIC:
            raise Img3Error("missing img3 magic")
        full_size, _size_no_pack, _sig_area, ident_raw = struct.unpack_from("<III4s", blob, 4)
        if full_size > len(blob):
            raise Img3Error(f"img3 claims {full_size} bytes but blob has {len(blob)}")
        img = cls(_fourcc(ident_raw))
        off = HEADER_SIZE
        while off + TAG_HEADER_SIZE <= full_size:
            magic, total_len, data_len = struct.unpack_from("<4sII", blob, off)
            if total_len < TAG_HEADER_SIZE or off + total_len > full_size or data_len > total_len - TAG_HEADER_SIZE:
                raise Img3Error(f"corrupt tag at offset 0x{off:x}")
            data_start = off + TAG_HEADER_SIZE
            img.tags.append(
                Img3Tag(
                    _fourcc(magic),
                    blob[data_start : data_start + data_len],
                    blob[data_start + data_len : off + total_len],
                )
            )
            off += total_len
        return img

    def serialize(self) -> bytes:
        body = b""
        for tag in self.tags:
            total = TAG_HEADER_SIZE + len(tag.data) + len(tag.padding)
            body += struct.pack("<4sII", _raw_fourcc(tag.name), total, len(tag.data)) + tag.data + tag.padding
        full = HEADER_SIZE + len(body)
        # signed area covers everything after the shsh tag starts; we only build unsigned test images
        return struct.pack("<4sIII4s", IMG3_MAGIC[::-1], full, full - HEADER_SIZE, 0, _raw_fourcc(self.ident)) + body

    def find(self, name: str) -> Img3Tag | None:
        return next((t for t in self.tags if t.name == name), None)

    @property
    def data(self) -> bytes:
        tag = self.find("DATA")
        if tag is None:
            raise Img3Error("img3 has no DATA tag")
        return tag.data

    @property
    def kbags(self) -> list[Kbag]:
        return [Kbag.parse(t.data) for t in self.tags if t.name == "KBAG"]

    @property
    def production_kbag(self) -> Kbag | None:
        return next((k for k in self.kbags if k.crypt_state == KBAG_PRODUCTION), None)

    @property
    def encrypted(self) -> bool:
        return bool(self.kbags)


def aes_cbc_decrypt(data: bytes, iv: bytes, key: bytes) -> bytes:
    """decrypts whole blocks only; img3 leaves a trailing partial block in plaintext."""
    if len(iv) != 16 or len(key) not in (16, 24, 32):
        raise Img3Error("bad iv or key length")
    whole = len(data) - len(data) % 16
    dec = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    return dec.update(data[:whole]) + dec.finalize() + data[whole:]


def aes_cbc_encrypt(data: bytes, iv: bytes, key: bytes) -> bytes:
    whole = len(data) - len(data) % 16
    enc = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    return enc.update(data[:whole]) + enc.finalize() + data[whole:]


def decrypt_payload(img: Img3, iv: bytes, key: bytes) -> bytes:
    if not img.encrypted:
        return img.data
    tag = img.find("DATA")
    if tag is None:
        raise Img3Error("img3 has no DATA tag")
    # the ciphertext is block padded and spills into the tag padding, so the last
    # partial block can only be decrypted by borrowing those padding bytes
    size = len(tag.data)
    padded = (size + 15) & ~15
    cipher_text = (tag.data + tag.padding)[:padded]
    if len(cipher_text) < padded:
        return aes_cbc_decrypt(tag.data, iv, key)
    return aes_cbc_decrypt(cipher_text, iv, key)[:size]
