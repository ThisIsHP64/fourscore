"""decodes iboot's ibootim images (the apple logo) into a framebuffer for the boot bundle.

the image is a 64 byte header followed by an lzss stream. the header carries the colorspace
("grey" is one gray and one alpha byte per pixel, "argb" is four) and the pixel size. the
lzss variant is the same okumura flavour the kernelcache uses, so lzss.decompress_raw applies.
"""

from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass

from .lzss import LzssError, decompress_raw

IBOOTIM_MAGIC = b"iBootIm\x00"
HEADER_SIZE = 0x40
# the fourcc fields are stored byte reversed, like img3 tags
COLORSPACE_BYTES = {"grey": 2, "argb": 4}
_HEADER = struct.Struct("<8sI4s4sHH")


class BootLogoError(ValueError):
    """raised when an ibootim image is malformed or uses an unsupported colorspace."""


@dataclass(frozen=True)
class IBootImage:
    width: int
    height: int
    colorspace: str
    pixels: bytes


def parse_ibootim(blob: bytes) -> IBootImage:
    if len(blob) < HEADER_SIZE:
        raise BootLogoError("ibootim header truncated")
    magic, adler, comp, color, width, height = _HEADER.unpack_from(blob, 0)
    if magic != IBOOTIM_MAGIC:
        raise BootLogoError("not an ibootim image")
    # the checksum covers everything after the magic and the checksum field itself
    if zlib.adler32(blob[12:]) != adler:
        raise BootLogoError("ibootim checksum mismatch")
    if comp[::-1] != b"lzss":
        raise BootLogoError(f"unsupported ibootim compression {comp[::-1]!r}")
    space = color[::-1].decode("ascii", errors="replace")
    per_pixel = COLORSPACE_BYTES.get(space)
    if per_pixel is None:
        raise BootLogoError(f"unsupported ibootim colorspace {space!r}")
    if width == 0 or height == 0:
        raise BootLogoError("ibootim has no pixels")
    try:
        pixels = decompress_raw(blob[HEADER_SIZE:], width * height * per_pixel)
    except LzssError as exc:
        raise BootLogoError(f"ibootim data is corrupt: {exc}") from exc
    if len(pixels) != width * height * per_pixel:
        raise BootLogoError("ibootim data has the wrong length")
    return IBootImage(width, height, space, pixels)


def _luminance(img: IBootImage, index: int) -> tuple[int, int, int]:
    """returns r, g, b of one pixel as iboot composes it over a black screen.

    the logo files store transparency inverted: the apple shape has alpha 0 and a metallic gray
    gradient, the surround has alpha 255, so the visible value is gray * (255 - alpha) / 255.
    """
    if img.colorspace == "grey":
        gray, alpha = img.pixels[index * 2], img.pixels[index * 2 + 1]
        value = gray * (255 - alpha) // 255
        return value, value, value
    blue, green, red, alpha = img.pixels[index * 4:index * 4 + 4]
    scale = 255 - alpha
    return red * scale // 255, green * scale // 255, blue * scale // 255


def render_framebuffer(img: IBootImage, width: int, height: int) -> bytes:
    """centers the image on a black xrgb8888 framebuffer of the given size."""
    if img.width > width or img.height > height:
        raise BootLogoError("image is larger than the framebuffer")
    out = bytearray(width * height * 4)
    left = (width - img.width) // 2
    top = (height - img.height) // 2
    for y in range(img.height):
        row = ((top + y) * width + left) * 4
        for x in range(img.width):
            red, green, blue = _luminance(img, y * img.width + x)
            out[row + x * 4:row + x * 4 + 3] = bytes((blue, green, red))
    return bytes(out)
