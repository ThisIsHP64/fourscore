from __future__ import annotations

import hashlib
import hmac
import plistlib
import struct
import zlib
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.keywrap import aes_key_unwrap

from fourscore_tools import effaceable as ef, keybag as kb, nandimg as ni
from fourscore_tools.devices import DEVICES


def _cbc_decrypt(key: bytes, iv: bytes, data: bytes) -> bytes:
    dec = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    return dec.update(data) + dec.finalize()


def test_effaceable_round_trip_and_reference_crc() -> None:
    lockers = [ef.Locker("BAG1", ef.bag1_locker_data(bytes(range(16)), bytes(range(32)))),
               ef.Locker("Dkey", b"\x07" * 40)]
    unit = ef.build_unit(lockers, generation=5, nonce=bytes(range(16)))
    assert len(unit) == ef.UNIT_BYTES
    generation, parsed = ef.parse_unit(unit)
    assert generation == 5
    assert parsed["BAG1"] == lockers[0].data and parsed["Dkey"] == lockers[1].data
    # the reference check_effaceable_header chain: header xor, bytes 0x20..0x3c, then the body
    z = bytes(a ^ b for a, b in zip(unit[:16], unit[16:32]))
    assert z[:4] == b"ecaF"
    want = zlib.crc32(unit[0x40:0x40 + 960], zlib.crc32(unit[0x20:0x3C], zlib.crc32(z))) & 0xFFFFFFFF
    assert struct.unpack_from("<I", unit, 0x3C)[0] == want
    # a locker on flash starts with 'kL', a length and the reversed tag name
    assert unit[0x40:0x48] == b"kL" + struct.pack("<H", 52) + b"1GAB"


def test_effaceable_rejects_corruption_and_overflow() -> None:
    unit = bytearray(ef.build_unit([ef.Locker("BAG1", ef.bag1_locker_data(bytes(16), bytes(32)))]))
    unit[0x50] ^= 1
    with pytest.raises(ef.EffaceableError, match="crc"):
        ef.parse_unit(bytes(unit))
    with pytest.raises(ef.EffaceableError, match="exceed"):
        ef.pack_lockers([ef.Locker("big1", bytes(900)), ef.Locker("big2", bytes(900))])
    with pytest.raises(ef.EffaceableError, match="4 characters"):
        ef.pack_lockers([ef.Locker("toolong", b"")])


def test_device_key_matches_cdma_synthetic_key() -> None:
    # cdma.c: key[i] = 0xa5 ^ (i * 7) ^ (selector * 0x3d)
    assert kb.synthetic_uid_key(0)[:4] == bytes([0xA5, 0xA2, 0xAB, 0xB0])
    assert kb.synthetic_uid_key(1)[0] == 0xA5 ^ 0x3D
    assert kb.derive_device_key(kb.KEY835_INPUT, 1) != kb.derive_device_key(kb.KEY835_INPUT, 2)
    assert len(kb.derive_device_key(kb.KEY835_INPUT, 1)) == 16


def test_keystore_is_consistent_end_to_end() -> None:
    store = kb.build_keystore(selector=2, rng=kb.seeded_rng(7))
    _, lockers = ef.parse_unit(store.effaceable_unit)
    magic, iv, key = struct.unpack("<I16s32s", lockers["BAG1"])
    assert magic == ef.BAG1_MAGIC

    # keybagd: decrypt _MKBPAYLOAD with the BAG1 locker, compare iv and wipe id
    outer = plistlib.loads(store.systembag)
    assert outer["_MKBWIPEID"] == ef.BAG1_MAGIC and outer["_MKBIV"] == iv
    unpadder = padding.PKCS7(128).unpadder()
    raw = _cbc_decrypt(key, iv, outer["_MKBPAYLOAD"])
    inner = plistlib.loads(unpadder.update(raw) + unpadder.finalize())
    assert plistlib.loads(inner["OpaqueStuff"]) == {"keyboardType": 0}
    blob = inner["KeyBagKeys"]
    assert blob == store.keybag.blob

    # kernel: verify SIGN, unwrap HMCK and class keys with key 0x835
    top = dict(kb.parse_tlv(blob))
    device_key = kb.derive_device_key(kb.KEY835_INPUT, 2)
    items = kb.parse_tlv(top[b"DATA"])
    attrs = {tag: value for tag, value in items[:7]}
    assert struct.unpack(">I", attrs[b"VERS"])[0] == 3 and struct.unpack(">I", attrs[b"TYPE"])[0] == 0
    hmck = aes_key_unwrap(device_key, attrs[b"HMCK"])
    assert top[b"SIGN"] == hmac.new(top[b"DATA"], hmck, hashlib.sha1).digest()
    classes: dict[int, bytes] = {}
    current: dict[bytes, bytes] = {}
    for tag, value in items[7:]:
        if tag == b"UUID" and current:
            classes[struct.unpack(">I", current[b"CLAS"])[0]] = _cbc_decrypt(device_key, bytes(16), current[b"WPKY"])
            current = {}
        current[tag] = value
    classes[struct.unpack(">I", current[b"CLAS"])[0]] = _cbc_decrypt(device_key, bytes(16), current[b"WPKY"])
    assert classes == store.keybag.class_keys and sorted(classes) == list(range(1, 12))


def test_sign_follows_the_keybag_version() -> None:
    for version, swapped in ((3, True), (kb.PLAIN_SIGN_VERSION, False)):
        store = kb.build_keystore(selector=0, rng=kb.seeded_rng(7), version=version)
        top = dict(kb.parse_tlv(store.keybag.blob))
        attrs = dict(kb.parse_tlv(top[b"DATA"])[:7])
        assert struct.unpack(">I", attrs[b"VERS"])[0] == version
        hmck, data = store.keybag.hmac_key, top[b"DATA"]
        key, message = (data, hmck) if swapped else (hmck, data)
        assert top[b"SIGN"] == hmac.new(key, message, hashlib.sha1).digest()


def test_every_phone_names_its_keybag_version() -> None:
    assert {name: device.keybag_version for name, device in DEVICES.items()} == {"iphone4": 3, "iphone5": 4}


def test_seeded_rng_is_reproducible() -> None:
    a, b = kb.seeded_rng(3), kb.seeded_rng(3)
    assert a(100) == b(100) and a(5) == b(5)
    assert kb.seeded_rng(4)(16) != kb.seeded_rng(3)(16)


def test_effaceable_unit_lands_in_plog_page(tmp_path: Path) -> None:
    unit = ef.build_unit([ef.Locker("BAG1", ef.bag1_locker_data(bytes(16), bytes(32)))])
    with ni.NandImage(tmp_path / "n.img") as img:
        ni.write_effaceable_unit(img, unit)
        for chip in ni.virtual_ces():
            programmed, data, _ = img.read_page(chip, 1 * ni.PAGES_PER_BLOCK + ni.EFFACEABLE_PAGE)
            assert programmed and data[:ef.UNIT_BYTES] == unit
