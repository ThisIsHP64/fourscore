"""system keybag (systembag.kb) generation, the offline equivalent of what a restore creates.

two files carry the keystore state: the BAG1 locker in effaceable storage (effaceable.py)
and /private/var/keybags/systembag.kb. keybagd decrypts the second with the first, then hands
the inner DATA/SIGN blob to AppleKeyStore. formats follow keybagd (static analysis of
MobileKeyBag-64.1) and the iphone-dataprotection reference (keystore/keybag.py).

the device key (key 0x835) normally comes from the fused uid. the emulated aes engine uses a
synthetic uid key (qemu/hw/arm/s5l8930/cdma.c, cdma_aes_key), so the same constant is derived
here and the keybag stays consistent with what the kernel computes.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import plistlib
import struct
from collections.abc import Callable
from dataclasses import dataclass

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.keywrap import aes_key_wrap

from .effaceable import BAG1_MAGIC, Locker, bag1_locker_data, build_unit

RandomSource = Callable[[int], bytes]

KEYBAG_TYPE_SYSTEM = 0
WRAP_DEVICE = 1
# protection classes in a system keybag: 1 to 5 are file classes, 6 to 11 keychain classes
CLASS_IDS = tuple(range(1, 12))
KEY835_INPUT = bytes([0x01]) * 16
KEY89B_INPUT = bytes([0x18, 0x3E, 0x99, 0x67, 0x6B, 0xB0, 0x3C, 0x54,
                      0x6F, 0xA4, 0x68, 0xF5, 0x1C, 0x0C, 0xBD, 0x49])


# from this keybag version on, AppleKeyStore signs with the hmac's key and message in their places
PLAIN_SIGN_VERSION = 4


class KeybagError(ValueError):
    """raised for malformed keybag inputs."""


def synthetic_uid_key(selector: int) -> bytes:
    """the 32 byte key cdma.c hands out for hardware key selector bits 22:21."""
    return bytes((0xA5 ^ (i * 7) ^ (selector * 0x3D)) & 0xFF for i in range(32))


def derive_device_key(constant: bytes, selector: int, key_bits: int = 128) -> bytes:
    """aes cbc (zero iv) encryption of a constant under the synthetic uid key, like key 0x835."""
    if key_bits not in (128, 192, 256):
        raise KeybagError("key_bits must be 128, 192 or 256")
    key = synthetic_uid_key(selector)[: key_bits // 8]
    enc = Cipher(algorithms.AES(key), modes.CBC(bytes(16))).encryptor()
    return enc.update(constant) + enc.finalize()


def _cbc_encrypt(key: bytes, iv: bytes, data: bytes, pad: bool) -> bytes:
    if pad:
        padder = padding.PKCS7(128).padder()
        data = padder.update(data) + padder.finalize()
    enc = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    return enc.update(data) + enc.finalize()


def _tlv(tag: bytes, value: bytes) -> bytes:
    return tag + struct.pack(">I", len(value)) + value


def _tlv_int(tag: bytes, value: int) -> bytes:
    return _tlv(tag, struct.pack(">I", value))


@dataclass(frozen=True)
class SystemKeybag:
    blob: bytes
    hmac_key: bytes
    class_keys: dict[int, bytes]


def build_keybag_blob(device_key: bytes, rng: RandomSource = os.urandom, version: int = 3,
                      swap_sign_args: bool = True) -> SystemKeybag:
    """DATA and SIGN blob for a system keybag whose class keys are all wrapped by the device key.

    with no passcode set every class is wrapped by the device key alone (WRAP 1), so the
    keystore considers the device unlocked. HMCK is 32 random bytes wrapped by the device key.
    swap_sign_args mirrors the quirk of versions below 4, where the hmac key and message are swapped.
    """
    if len(device_key) != 16:
        raise KeybagError("device key must be 16 bytes")
    hmck = rng(32)
    items = bytearray()
    items += _tlv_int(b"VERS", version)
    items += _tlv_int(b"TYPE", KEYBAG_TYPE_SYSTEM)
    items += _tlv(b"UUID", rng(16))
    items += _tlv(b"HMCK", aes_key_wrap(device_key, hmck))
    items += _tlv_int(b"WRAP", WRAP_DEVICE)
    items += _tlv(b"SALT", rng(20))
    items += _tlv_int(b"ITER", 1)
    class_keys: dict[int, bytes] = {}
    for clas in CLASS_IDS:
        key = rng(32)
        class_keys[clas] = key
        items += _tlv(b"UUID", rng(16))
        items += _tlv_int(b"CLAS", clas)
        items += _tlv_int(b"WRAP", WRAP_DEVICE)
        items += _tlv_int(b"KTYP", 0)
        # device wrapped class keys are plain aes cbc (zero iv) ciphertexts, not rfc 3394 wraps
        items += _tlv(b"WPKY", _cbc_encrypt(device_key, bytes(16), key, pad=False))
    data = bytes(items)
    if swap_sign_args:
        sign = hmac.new(data, hmck, hashlib.sha1).digest()
    else:
        sign = hmac.new(hmck, data, hashlib.sha1).digest()
    blob = _tlv(b"DATA", data) + _tlv(b"SIGN", sign)
    return SystemKeybag(blob, hmck, class_keys)


def build_systembag_file(keybag_blob: bytes, bag1_iv: bytes, bag1_key: bytes,
                         keyboard_type: int = 0) -> bytes:
    """binary plist for /private/var/keybags/systembag.kb."""
    if len(bag1_iv) != 16 or len(bag1_key) != 32:
        raise KeybagError("BAG1 needs a 16 byte iv and a 32 byte key")
    opaque = plistlib.dumps({"keyboardType": keyboard_type}, fmt=plistlib.FMT_BINARY)
    inner = plistlib.dumps({"KeyBagKeys": keybag_blob, "OpaqueStuff": opaque}, fmt=plistlib.FMT_BINARY)
    payload = _cbc_encrypt(bag1_key, bag1_iv, inner, pad=True)
    return plistlib.dumps(
        {"_MKBPAYLOAD": payload, "_MKBIV": bag1_iv, "_MKBWIPEID": BAG1_MAGIC},
        fmt=plistlib.FMT_BINARY,
    )


def parse_tlv(blob: bytes) -> list[tuple[bytes, bytes]]:
    """splits a TLV stream (4 byte tag, big endian u32 length, value)."""
    out: list[tuple[bytes, bytes]] = []
    off = 0
    while off + 8 <= len(blob):
        tag = blob[off:off + 4]
        length = struct.unpack_from(">I", blob, off + 4)[0]
        if off + 8 + length > len(blob):
            raise KeybagError("tlv item runs past the end of the blob")
        out.append((tag, blob[off + 8:off + 8 + length]))
        off += 8 + length
    return out


# hardware key selector (bits 22:21 of the cdma aes config) the kernel uses for the uid key.
# measured with the cdma debug log: every hardware key context the kernel programs has selector 0,
# and the keybag built for it is accepted by AppleKeyStore
DEFAULT_UID_SELECTOR = 0


def seeded_rng(seed: int) -> RandomSource:
    """deterministic byte source (sha256 counter mode) for reproducible images and tests."""
    state = {"counter": 0}

    def rng(count: int) -> bytes:
        out = bytearray()
        while len(out) < count:
            block = struct.pack(">QQ", seed & 0xFFFFFFFFFFFFFFFF, state["counter"])
            out += hashlib.sha256(b"fourscore-keystore" + block).digest()
            state["counter"] += 1
        return bytes(out[:count])

    return rng


@dataclass(frozen=True)
class Keystore:
    effaceable_unit: bytes
    systembag: bytes
    keybag: SystemKeybag


def build_keystore(selector: int = DEFAULT_UID_SELECTOR, rng: RandomSource = os.urandom,
                   version: int = 3) -> Keystore:
    """everything a restore would leave behind: the BAG1 locker unit and systembag.kb."""
    bag1_iv, bag1_key = rng(16), rng(32)
    keybag = build_keybag_blob(derive_device_key(KEY835_INPUT, selector), rng, version,
                                version < PLAIN_SIGN_VERSION)
    systembag = build_systembag_file(keybag.blob, bag1_iv, bag1_key)
    unit = build_unit([Locker("BAG1", bag1_locker_data(bag1_iv, bag1_key))], nonce=rng(16))
    return Keystore(unit, systembag, keybag)
