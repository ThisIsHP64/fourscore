#!/usr/bin/env python3
"""renders the small phone pictures of the launcher's first screen from a device frame.

a one off asset step, not part of the fourscore_tools package: it needs pillow, which the system
python has and the project venv does not. run it from the project root, once per phone:

    python3 -I tools/skins/make_chooser.py assets/skins/black/frame.png assets/chooser/iphone4 --height 256
    python3 -I tools/skins/make_chooser.py assets/skins/iphone5/black/frame.png assets/chooser/iphone5 --height 275

tk can only scale a picture by whole numbers, so there is one file for each scale of the window.
the heights are in points and keep the real phones' proportions, 115.2 mm against 123.8 mm.

the pictures are derived from the frames and stay under their licence, cc by-sa 3.0; see
assets/skins/LICENSE.md.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from PIL import Image

# the scales the window picks by itself, and the largest one FOURSCORE_UI_SCALE allows
SCALES = (1.25, 1.5, 2.0, 3.0)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("frame", type=Path, help="device frame image (png with transparency)")
    parser.add_argument("output", type=Path, help="folder to write the pictures to")
    parser.add_argument("--height", type=int, required=True, help="the phone's height in points")
    args = parser.parse_args(argv)
    try:
        args.output.mkdir(parents=True, exist_ok=True)
        with Image.open(args.frame) as image:
            frame = image.convert("RGBA")
        for scale in SCALES:
            h = round(args.height * scale)
            w = round(frame.width * h / frame.height)
            path = args.output / f"{round(scale * 100)}.png"
            frame.resize((w, h), Image.Resampling.LANCZOS).save(path, optimize=True)
            print(f"wrote {path} ({w}x{h})")
    except OSError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
