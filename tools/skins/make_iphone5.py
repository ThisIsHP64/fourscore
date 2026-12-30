#!/usr/bin/env python3
"""makes the black and white iphone 5 frames and their layouts from one picture of the phone.

a one off asset step, not part of the fourscore_tools package: it needs pillow, numpy and scipy, which the
system python has and the project venv does not. run it from the project root:

    python3 -I tools/skins/make_iphone5.py IPhone_5.png assets/skins/iphone5

the picture is "IPhone 5.png" by Zach Vega (wikimedia commons, cc by-sa 3.0), so both frames are derived works
under the same licence; see assets/skins/LICENSE.md.

the picture's screen opening is 1% shorter than the real panel. the phone keeps its proportions, and the panel
covers a few rows of glass above and below the opening.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sys
from pathlib import Path

import numpy as np
from numpy.typing import NDArray
from PIL import Image
from scipy import ndimage

# every position below was measured in this file
SOURCE_SHA1 = "bcba631d1b1506d6ffc6d8000df12f645c422846"
# the screen opening, as left, top, right, and bottom edges
OPENING = (323.0, 725.0, 2205.0, 4037.0)
# the body without its buttons; everything is trimmed to it, with room for the buttons and the soft edge
BODY = (180.0, 93.0, 2341.0, 4650.0)
PANEL = (640, 1136)
SCALE = PANEL[0] / (OPENING[2] - OPENING[0])
# whole pixels from the frame's edges to the opening, so the panel lands on the pixel grid
LEFT, TOP, RIGHT, BOTTOM = 56, 222, 47, 209

# the metal and its polished edge reach this far in from the outline
BAND = 43.0
HOME_CENTRE, HOME_RADIUS = (1263.0, 4313.5), 200.5
CAMERA_CENTRE, CAMERA_RADIUS = (1260.0, 318.0), 42.0
EARPIECE = (1071.0, 441.0, 1464.0, 531.0)
# the window of the light and proximity sensors, about 1.8 mm wide. black glass hides it, so the picture has none;
# this is where photos of white phones show it
SENSOR_CENTRE, SENSOR_RADIUS = (932.0, 486.0), 32.5
SENSOR_RIM, SENSOR_GLASS = np.array([52.0, 52.0, 55.0]), np.array([24.0, 24.0, 25.5])
WHITE_GLASS = np.array([246.0, 246.0, 244.0])

# where the buttons are drawn: rows on the left side, and columns on top
RINGER, VOLUME_UP, VOLUME_DOWN = (718.0, 931.0), (1151.0, 1312.0), (1530.0, 1690.0)
POWER = (1626.0, 1981.0)
# the drawn buttons are only a few pixels deep, so the clickable areas reach into the body
BUTTON_DEPTH = 24
BACKGROUND = "#202124"

Pixels = NDArray[np.float64]


def to_x(x: float) -> float:
    return (x - OPENING[0]) * SCALE + LEFT


def to_y(y: float) -> float:
    return (y - OPENING[1]) * SCALE + TOP


def opening_height() -> int:
    return round((OPENING[3] - OPENING[1]) * SCALE)


def panel_top() -> int:
    return TOP - (PANEL[1] - opening_height()) // 2


def black_frame(src: Image.Image) -> Pixels:
    """the picture, trimmed and at the panel's scale."""
    width, height = LEFT + PANEL[0] + RIGHT, TOP + opening_height() + BOTTOM
    x0, y0 = OPENING[0] - LEFT / SCALE, OPENING[1] - TOP / SCALE
    box = (x0, y0, x0 + width / SCALE, y0 + height / SCALE)
    out = src.convert("RGBA").resize((width, height), Image.Resampling.BICUBIC, box=box)
    return np.asarray(out, dtype=np.float64)


def distance(shape: tuple[int, ...], centre: tuple[float, float]) -> Pixels:
    yy, xx = np.mgrid[0 : shape[0], 0 : shape[1]]
    return np.asarray(np.hypot(xx + 0.5 - to_x(centre[0]), yy + 0.5 - to_y(centre[1])))


def slot_distance(shape: tuple[int, ...], box: tuple[float, float, float, float]) -> Pixels:
    """distance from the outline of a stadium (straight top and bottom, round ends), negative inside."""
    x0, y0, x1, y1 = to_x(box[0]), to_y(box[1]), to_x(box[2]), to_y(box[3])
    yy, xx = np.mgrid[0 : shape[0], 0 : shape[1]] + 0.5
    r = (y1 - y0) / 2
    dx = np.maximum(np.maximum(x0 + r - xx, xx - (x1 - r)), 0)
    return np.asarray(np.hypot(dx, yy - (y0 + y1) / 2) - r)


def whiten(black: Pixels) -> Pixels:
    """silver metal, white glass, and a light home button; the camera and the earpiece stay dark, and the sensors show."""
    shape = black.shape[:2]
    alpha = black[..., 3]
    lum = black[..., :3] @ np.array([0.299, 0.587, 0.114])
    body = np.zeros(shape, dtype=bool)
    rows = slice(round(to_y(BODY[1])), round(to_y(BODY[3])))
    columns = slice(round(to_x(BODY[0])), round(to_x(BODY[2])))
    body[rows, columns] = alpha[rows, columns] > 128
    depth = ndimage.distance_transform_edt(np.pad(body, 1))[1:-1, 1:-1]
    metal = depth <= BAND * SCALE
    home = distance(shape, HOME_CENTRE) - HOME_RADIUS * SCALE
    glass = ~metal

    out = black.copy()
    # the black metal has little relief, which is spread out so that the polished edge still shows
    out[metal, :3] = np.clip(172.0 + lum[metal] * 0.9, 0, 244)[:, None]
    # the glare lifts the white slightly, so both frames read as the same phone
    out[glass, :3] = WHITE_GLASS - 8.0 + np.clip(lum[glass] / 170.0, 0, 1)[:, None] * 9.0
    button = glass & (home <= 0)
    out[button, :3] = np.clip(250.0 - lum[button] * 0.62, 120, 250)[:, None]
    # keeps the button visible on white glass
    out[glass & (np.abs(home) < 1.5), :3] = 205.0
    dark = np.minimum(distance(shape, CAMERA_CENTRE) - CAMERA_RADIUS * SCALE, slot_distance(shape, EARPIECE))
    # partly covered pixels at the outline mix with the glass
    share = np.clip(0.5 - dark, 0, 1)[:, :, None]
    out[..., :3] = black[..., :3] * share + out[..., :3] * (1 - share)
    edge = distance(shape, SENSOR_CENTRE) - SENSOR_RADIUS * SCALE
    share = np.clip(0.5 - edge, 0, 1)[:, :, None]
    window = np.where(edge[:, :, None] > -2, SENSOR_RIM, SENSOR_GLASS)
    out[..., :3] = window * share + out[..., :3] * (1 - share)
    return out


def layout(width: int, height: int) -> dict[str, object]:
    def side(rows: tuple[float, float]) -> list[int]:
        top = math.floor(to_y(rows[0]))
        return [0, top, BUTTON_DEPTH, math.ceil(to_y(rows[1])) - top]

    left, r = math.floor(to_x(POWER[0])), HOME_RADIUS * SCALE
    return {
        "frame": "frame.png",
        "size": [width, height],
        "screen": [LEFT, panel_top()],
        "background": BACKGROUND,
        "buttons": {
            "home": [round(to_x(HOME_CENTRE[0]) - r), round(to_y(HOME_CENTRE[1]) - r), round(2 * r), round(2 * r)],
            "power": [left, 0, math.ceil(to_x(POWER[1])) - left, BUTTON_DEPTH],
            "ringer": side(RINGER),
            "volume-up": side(VOLUME_UP),
            "volume-down": side(VOLUME_DOWN),
        },
    }


def _dump(table: dict[str, object]) -> str:
    """json with each list on one line."""
    return re.sub(r"\[[^]]*\]", lambda m: " ".join(m.group().split()).replace("[ ", "[").replace(" ]", "]"),
                  json.dumps(table, indent=4)) + "\n"


def write(folder: Path, pixels: Pixels) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    height, width = pixels.shape[:2]
    Image.fromarray(np.clip(pixels, 0, 255).round().astype(np.uint8)).save(folder / "frame.png", optimize=True)
    (folder / "skin.json").write_text(_dump(layout(width, height)))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("source", type=Path, help="IPhone 5.png from wikimedia commons")
    ap.add_argument("out", type=Path, help="folder for the black and white frames")
    args = ap.parse_args(argv)
    try:
        digest = hashlib.sha1(args.source.read_bytes()).hexdigest()
        if digest != SOURCE_SHA1:
            print(f"make_iphone5: {args.source} is not the measured picture (sha1 {digest})", file=sys.stderr)
            return 1
        black = black_frame(Image.open(args.source))
        write(args.out / "black", black)
        write(args.out / "white", whiten(black))
    except OSError as e:
        print(f"make_iphone5: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
