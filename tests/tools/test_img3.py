from __future__ import annotations

import os

import pytest

from fourscore_tools import img3

IV = bytes(range(16))
KEY = bytes(range(32, 64))


def _encrypted_image(plain: bytes) -> img3.Img3:
    padded = (len(plain) + 15) & ~15
    cipher = img3.aes_cbc_encrypt(plain + b"\x00" * (padded - len(plain)), IV, KEY)
    kbag = img3.Kbag(img3.KBAG_PRODUCTION, 256, b"\xaa" * 16, b"\xbb" * 32)
    return img3.Img3(
        "krnl",
        [
            img3.Img3Tag("TYPE", b"lnrk"),
            img3.Img3Tag("DATA", cipher[: len(plain)], cipher[len(plain) :]),
            img3.Img3Tag("KBAG", kbag.serialize()),
        ],
    )


def test_roundtrip_preserves_tags_and_padding() -> None:
    original = _encrypted_image(os.urandom(1000))
    parsed = img3.Img3.parse(original.serialize())
    assert parsed.ident == "krnl"
    assert [t.name for t in parsed.tags] == ["TYPE", "DATA", "KBAG"]
    assert parsed.serialize() == original.serialize()


@pytest.mark.parametrize("size", [16, 1000, 1001, 4095])
def test_decrypt_handles_partial_final_block(size: int) -> None:
    plain = os.urandom(size)
    parsed = img3.Img3.parse(_encrypted_image(plain).serialize())
    assert img3.decrypt_payload(parsed, IV, KEY) == plain


def test_kbag_fields() -> None:
    parsed = img3.Img3.parse(_encrypted_image(b"x" * 32).serialize())
    kbag = parsed.production_kbag
    assert kbag is not None
    assert kbag.key_bits == 256
    assert kbag.wrapped_hex == "aa" * 16 + "bb" * 32


def test_unencrypted_payload_returned_as_is() -> None:
    image = img3.Img3("logo", [img3.Img3Tag("DATA", b"plain")])
    assert img3.decrypt_payload(img3.Img3.parse(image.serialize()), IV, KEY) == b"plain"


@pytest.mark.parametrize("blob", [b"", b"nope" + b"\x00" * 16, b"3gmI" + b"\xff" * 16])
def test_rejects_garbage(blob: bytes) -> None:
    with pytest.raises(img3.Img3Error):
        img3.Img3.parse(blob)


def test_rejects_tag_overrunning_container() -> None:
    blob = bytearray(img3.Img3("test", [img3.Img3Tag("DATA", b"abcd")]).serialize())
    blob[24:28] = (0xFFFF).to_bytes(4, "little")
    with pytest.raises(img3.Img3Error):
        img3.Img3.parse(bytes(blob))
