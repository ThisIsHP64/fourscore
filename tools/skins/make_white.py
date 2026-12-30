#!/usr/bin/env python3
"""derives the white iphone 4 frame from the black one.

a one off asset step, not part of the fourscore_tools package: it needs pillow, numpy and scipy,
which the system python has and the project venv does not. run it from the project root:

    python3 -I tools/skins/make_white.py assets/skins/black/frame.png assets/skins/white/frame.png

the black frame is, from the outside in: a polished steel band about 8 px wide, a black gasket of
about 8 px, then the glass. the white model has the same steel band, a light gasket, white glass and
a white home button with a grey square, while the camera and the earpiece slot stay dark. the glass
of the black frame carries a diagonal glare; its brightness is kept as a faint lift of the white so
the two skins read as the same object.

black glass hides the window of the light and proximity sensors, so the black frame has none. on the white
model it is a dark pill above the earpiece, which is drawn here; its place and size were measured on photos.

the black frame is "IPhone 4 Mock No Shadow PSD.png" by Justin14 (wikimedia commons, cc by-sa 3.0), so the
white frame this writes is a derived work under the same licence; see assets/skins/LICENSE.md.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np
from numpy.typing import NDArray
from PIL import Image
from scipy import ndimage

# where the body starts: the side buttons stick out left of x 7 and the power button above y 7
BODY_X0 = 7
BODY_Y0 = 7
# distance from the body edge in px: up to here steel band, then gasket, then glass
BAND_DEPTH = 8.5
GASKET_DEPTH = 16.5
# features of the black frame that keep their own look or get their own treatment
HOME_CENTRE = (380.0, 1361.0)
HOME_RADIUS = 73.0
CAMERA_CENTRE = (256.0, 135.0)
CAMERA_RADIUS = 20.0
EARPIECE_BOX = (314, 116, 460, 156)
# the sensors' window, about 6 mm by 1.4 mm on the phone
SENSOR_BOX = (348, 63, 426, 81)
SENSOR_RIM, SENSOR_GLASS = np.array([52.0, 52.0, 55.0]), np.array([24.0, 24.0, 25.5])

WHITE_GLASS = np.array([246.0, 246.0, 244.0])


def luminance(rgb: NDArray[np.float64]) -> NDArray[np.float64]:
    return rgb @ np.array([0.299, 0.587, 0.114])


def disc(shape: tuple[int, int], centre: tuple[float, float], radius: float) -> NDArray[np.float64]:
    """distance of every pixel from centre, minus radius: negative inside the disc."""
    yy, xx = np.mgrid[0 : shape[0], 0 : shape[1]]
    return np.hypot(xx - centre[0], yy - centre[1]) - radius


def whiten(src: Image.Image, screen: tuple[int, int, int, int]) -> Image.Image:
    rgba = np.asarray(src.convert("RGBA"), dtype=np.float64)
    rgb = rgba[..., :3].copy()
    alpha = rgba[..., 3]
    h, w = alpha.shape
    lum = luminance(rgb)

    body = np.zeros((h, w), dtype=bool)
    body[BODY_Y0:, BODY_X0:] = alpha[BODY_Y0:, BODY_X0:] > 128
    # the body reaches the image's right and bottom edges; an empty border makes those count as outside too
    depth = ndimage.distance_transform_edt(np.pad(body, 1))[1:-1, 1:-1]

    home = disc((h, w), HOME_CENTRE, HOME_RADIUS)
    camera = disc((h, w), CAMERA_CENTRE, CAMERA_RADIUS)
    # the camera disc and the earpiece slot keep their pixels, the glass around them turns white
    keep = (camera < 0) | _inside_slot((h, w), EARPIECE_BOX)
    sx, sy, sw, sh = screen
    keep[sy : sy + sh, sx : sx + sw] = True

    # the band's width wavers by a pixel or two in the corners, so dark gasket pixels inside the band depth
    # (the band itself is polished steel, never that dark away from its anti-aliased outer edge) are gasket too
    stray = (depth > 2.5) & (depth <= BAND_DEPTH) & (lum < 90)
    gasket = ((depth > BAND_DEPTH) & (depth <= GASKET_DEPTH)) | stray
    glass = (depth > GASKET_DEPTH) & (home > 0) & ~keep
    button = (home <= 0) & (depth > GASKET_DEPTH)

    out = rgb.copy()
    # the gasket's dark shading becomes a light grey with the same relief
    out[gasket] = (np.clip(212.0 + lum[gasket] * 0.5, 0, 240))[:, None] * np.ones(3)
    # the glass is white; the glare of the black frame (up to ~170) lifts it slightly
    lift = np.clip(lum[glass] / 170.0, 0.0, 1.0)[:, None]
    out[glass] = WHITE_GLASS - 8.0 + lift * 9.0
    # the home button turns white with a grey square; its dark dish becomes a light one
    out[button] = (np.clip(250.0 - lum[button] * 0.62, 120, 250))[:, None] * np.ones(3)
    # a thin grey ring keeps the button visible on white glass
    ring = (np.abs(home) < 1.5) & (depth > GASKET_DEPTH)
    out[ring] = np.array([205.0, 205.0, 205.0])
    edge = _slot_distance((h, w), SENSOR_BOX)
    window = np.where(edge[..., None] > -2, SENSOR_RIM, SENSOR_GLASS)
    # partly covered pixels at the outline mix with the glass
    share = np.clip(0.5 - edge, 0, 1)[..., None]
    out = window * share + out * (1 - share)
    result = np.dstack([np.clip(out, 0, 255), alpha]).astype(np.uint8)
    return Image.fromarray(result)


def _inside_slot(shape: tuple[int, int], box: tuple[int, int, int, int]) -> NDArray[np.bool_]:
    """the earpiece slot: a stadium (straight top and bottom, round ends) filling box less 2 px."""
    x0, y0, x1, y1 = box
    yy, xx = np.mgrid[0 : shape[0], 0 : shape[1]]
    r = (y1 - y0) / 2.0 - 2.0
    left, right = x0 + 2 + r, x1 - 2 - r
    dx = np.maximum(np.maximum(left - xx, xx - right), 0)
    return np.asarray(np.hypot(dx, yy - (y0 + y1) / 2.0) <= r, dtype=bool)


def _slot_distance(shape: tuple[int, int], box: tuple[int, int, int, int]) -> NDArray[np.float64]:
    """distance of every pixel's middle from the outline of a stadium filling box, negative inside."""
    x0, y0, x1, y1 = box
    yy, xx = np.mgrid[0 : shape[0], 0 : shape[1]] + 0.5
    r = (y1 - y0) / 2.0
    dx = np.maximum(np.maximum(x0 + r - xx, xx - (x1 - r)), 0)
    return np.asarray(np.hypot(dx, yy - (y0 + y1) / 2.0) - r)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("black", type=Path, help="black frame png")
    ap.add_argument("white", type=Path, help="white frame png to write")
    ap.add_argument("--layout", type=Path, help="skin.json giving the screen position (default: next to black)")
    args = ap.parse_args(argv)

    layout_path = args.layout or args.black.with_name("skin.json")
    try:
        layout = json.loads(layout_path.read_text())
        sx, sy = layout["screen"]
        src = Image.open(args.black)
    except (OSError, ValueError, KeyError) as e:
        print(f"make_white: {e}", file=sys.stderr)
        return 1
    white = whiten(src, (int(sx), int(sy), 640, 960))
    args.white.parent.mkdir(parents=True, exist_ok=True)
    white.save(args.white, optimize=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
