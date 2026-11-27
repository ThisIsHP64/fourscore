#!/usr/bin/env python3
"""renders the app icon of the desktop launcher from a device frame.

a one off asset step, not part of the fourscore_tools package: it needs pillow, which the system
python has and the project venv does not. run it from the project root:

    python3 -I tools/skins/make_icon.py assets/skins/black/frame.png assets/icon.png

the frame is taller than wide, so it is scaled to fit the square and centred on a transparent
background; desktops expect square icons and would stretch anything else.

the frame is "IPhone 4 Mock No Shadow PSD.png" by Justin14 (wikimedia commons, cc by-sa 3.0), so the
icon this writes is a derived work under the same licence; see assets/skins/LICENSE.md.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from PIL import Image

# 256 px is the largest size gnome draws in its app grid, smaller ones are scaled down from it
DEFAULT_SIZE = 256
# breathing room so the phone does not touch the icon edges
MARGIN = 8


def make_icon(frame: Image.Image, size: int) -> Image.Image:
    """the frame scaled to fit a size x size square, centred on transparency."""
    if size <= 2 * MARGIN:
        raise ValueError(f"icon size {size} leaves no room inside the {MARGIN} px margin")
    room = size - 2 * MARGIN
    scale = min(room / frame.width, room / frame.height)
    w, h = max(1, round(frame.width * scale)), max(1, round(frame.height * scale))
    phone = frame.convert("RGBA").resize((w, h), Image.Resampling.LANCZOS)
    icon = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    icon.alpha_composite(phone, ((size - w) // 2, (size - h) // 2))
    return icon


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("frame", type=Path, help="device frame image (png with transparency)")
    parser.add_argument("output", type=Path, help="icon png to write")
    parser.add_argument("--size", type=int, default=DEFAULT_SIZE, help=f"icon edge in pixels (default {DEFAULT_SIZE})")
    args = parser.parse_args(argv)
    try:
        with Image.open(args.frame) as frame:
            icon = make_icon(frame, args.size)
        icon.save(args.output, optimize=True)
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"wrote {args.output} ({args.size}x{args.size})")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
