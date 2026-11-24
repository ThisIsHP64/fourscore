from __future__ import annotations

import struct
import zlib
from pathlib import Path

import pytest

from fourscore_tools import bootlogo as bl

ROOT = Path(__file__).resolve().parents[2]
REAL_LOGO = ROOT / "firmware/decrypted/applelogo@2x.s5l8930x.img3.dec"


def _literals(data: bytes) -> bytes:
    body = bytearray()
    for start in range(0, len(data), 8):
        chunk = data[start:start + 8]
        body.append((1 << len(chunk)) - 1)
        body += chunk
    return bytes(body)


def _ibootim(width: int, height: int, pixels: bytes, space: bytes = b"grey") -> bytes:
    tail = b"lzss"[::-1] + space[::-1] + struct.pack("<HH", width, height) + bytes(0x40 - 0x18)
    tail += _literals(pixels)
    # the checksum covers the compression field onwards
    return bl.IBOOTIM_MAGIC + struct.pack("<I", zlib.adler32(tail)) + tail


def test_grey_image_composes_over_black() -> None:
    # pixel 0 opaque white shape (alpha 0), pixel 1 fully transparent surround (alpha 255)
    img = bl.parse_ibootim(_ibootim(2, 1, bytes([200, 0, 200, 255])))
    assert (img.width, img.height, img.colorspace) == (2, 1, "grey")
    fb = bl.render_framebuffer(img, 4, 3)
    assert len(fb) == 4 * 3 * 4
    row = (1 * 4 + 1) * 4
    assert fb[row:row + 8] == bytes([200, 200, 200, 0, 0, 0, 0, 0])
    assert fb[:row] == bytes(row)


def test_argb_image_swaps_to_xrgb() -> None:
    img = bl.parse_ibootim(_ibootim(1, 1, bytes([10, 20, 30, 0]), b"argb"))
    fb = bl.render_framebuffer(img, 1, 1)
    assert fb == bytes([10, 20, 30, 0])


def test_rejects_bad_magic_checksum_and_colorspace() -> None:
    good = _ibootim(1, 1, bytes([1, 2]))
    with pytest.raises(bl.BootLogoError):
        bl.parse_ibootim(b"X" + good[1:])
    with pytest.raises(bl.BootLogoError):
        bl.parse_ibootim(good[:-1] + b"\x7f")
    with pytest.raises(bl.BootLogoError):
        bl.parse_ibootim(_ibootim(1, 1, bytes([1, 2, 3]), b"rgb8"))
    with pytest.raises(bl.BootLogoError):
        bl.parse_ibootim(good[:10])


def test_image_larger_than_framebuffer_is_rejected() -> None:
    img = bl.parse_ibootim(_ibootim(2, 2, bytes(8)))
    with pytest.raises(bl.BootLogoError):
        bl.render_framebuffer(img, 1, 4)


@pytest.mark.skipif(not REAL_LOGO.exists(), reason="firmware not extracted")
def test_real_apple_logo_decodes_and_is_centered() -> None:
    img = bl.parse_ibootim(REAL_LOGO.read_bytes())
    assert (img.width, img.height) == (132, 164)
    fb = bl.render_framebuffer(img, 640, 960)
    assert len(fb) == 640 * 960 * 4
    assert max(fb) > 100
    # the corners stay black and the lit pixels sit inside the centered box
    assert fb[:64] == bytes(64)
    left, top = (640 - 132) // 2, (960 - 164) // 2
    for y in range(960):
        for x in range(0, 640, 4):
            if fb[(y * 640 + x) * 4] and not (left <= x < left + 132 and top <= y < top + 164):
                pytest.fail(f"lit pixel outside the logo box at {x},{y}")
