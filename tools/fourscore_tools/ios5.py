"""the ios 5 look of the launcher windows, drawn without any image library.

two halves. the raster half paints antialiased shapes (rounded rectangles, strokes, the
back button arrow) into rgba buffers and encodes them as png with zlib, so tk can show
them with alpha. the widget half lays out ios style screens on a tk canvas: a navigation
bar, grouped tables with switches, checkmarks and text fields, alerts, and a navigation
stack that slides screens in and out. colors were sampled from the phone's own Setup
Assistant and Settings screens.

screens describe themselves through Form calls and are redrawn whole after every change;
the images are cached, so a redraw only costs the canvas items.

a Theme says how all of this looks. the one here is ios 5's; ios7.py holds another, and
both draw the same screens, so the strings and the behavior exist only once.
"""
from __future__ import annotations

import base64
import functools
import math
import os
import random
import struct
import webbrowser
import zlib
from dataclasses import dataclass, field
from typing import Any, Callable, Sequence

RGB = tuple[int, int, int]
Stops = Sequence[tuple[float, str]]

# the two looks: Setup Assistant (linen, black bars) and Settings (pinstripes, blue bars)
SETUP, SETTINGS = "setup", "settings"

# ios points of the iphone screen; the window is this times the scale
SCREEN_W, SCREEN_H = 320, 480
NAV_H = 44
ROW_H = 44
GROUP_INSET = 10
CELL_PAD = 10

# sampled from the phone
COLORS = {
    "cell": "#f7f7f7",
    "cell_border": "#a1a7ad",
    "separator": "#cacaca",
    "separator_light": "#fcfcfc",
    "label": "#000000",
    "value": "#385487",
    "disabled": "#8e8e8e",
    "subtitle": "#7f7f7f",
    "ok": "#2e7d32",
    "bad": "#c41a16",
    "chevron": "#7f7f7f",
    "stripe_a": "#c5ccd4",
    "stripe_b": "#cbd2d8",
    "header": "#4c566c",
    "linen_text": "#ffffff",
    "linen_header": "#d4d4d6",
    "linen_shadow": "#1b1c1f",
    "select_top": "#058cf5",
    "select_bottom": "#015ee6",
}
BLUE_BAR: Stops = ((0.0, "#b4bfce"), (1.0, "#6d83a1"))
BLACK_BAR: Stops = ((0.0, "#686869"), (0.5, "#3a3a3c"), (0.5, "#232325"), (1.0, "#1f2022"))

# how often the activity spinner turns, about the phone's own speed
SPIN_MS = 80
SLIDE_MS = 380
FRAME_MS = 10
# a press that moves further than this many pixels scrolls instead
DRAG_SLOP = 6
# the slide to set up control's height in points
SLIDER_H = 52
# the height in points of the phone's bottom bar
BOTTOM_BAR = 95
# the build log keeps the phone's dark look rather than the linen
LOG_COLORS = {"background": "#1c1d20", "foreground": "#d6d6d8", "scrollbar": "#3a3b3e"}


def hex_rgb(text: str) -> RGB:
    return int(text[1:3], 16), int(text[3:5], 16), int(text[5:7], 16)


def hex_color(rgb: Sequence[float]) -> str:
    return "#%02x%02x%02x" % tuple(max(0, min(255, round(v))) for v in rgb[:3])


def mix(a: RGB, b: RGB, t: float) -> RGB:
    return (round(a[0] + (b[0] - a[0]) * t), round(a[1] + (b[1] - a[1]) * t), round(a[2] + (b[2] - a[2]) * t))


# the alert veil is black at this opacity
DIM_ALPHA = 120


def dimmed(color: str) -> str:
    """a color as it looks under the alert veil."""
    return hex_color(mix(hex_rgb(color), (0, 0, 0), DIM_ALPHA / 255))


def gradient(stops: Stops) -> Callable[[float], RGB]:
    """a color for t in 0..1; two stops at the same t make the hard edge of a glossy bar."""
    pts = [(t, hex_rgb(c)) for t, c in stops]

    def at(t: float) -> RGB:
        if t <= pts[0][0]:
            return pts[0][1]
        for (t0, c0), (t1, c1) in zip(pts, pts[1:]):
            if t <= t1:
                return c0 if t1 == t0 else mix(c0, c1, (t - t0) / (t1 - t0))
        return pts[-1][1]
    return at


def darker(stops: Stops, amount: float) -> Stops:
    """the same stops mixed toward black, for the pressed look of a button."""
    return tuple((t, hex_color(mix(hex_rgb(c), (0, 0, 0), amount))) for t, c in stops)


# raster


class Raster:
    """an rgba buffer with straight alpha, painted back to front."""

    def __init__(self, w: int, h: int) -> None:
        if w <= 0 or h <= 0:
            raise ValueError(f"raster size {w}x{h} is empty")
        self.w, self.h = w, h
        self.px = bytearray(w * h * 4)

    def blend(self, x: int, y: int, rgb: RGB, a: float) -> None:
        if a <= 0.0:
            return
        i = (y * self.w + x) * 4
        p = self.px
        if a >= 1.0:
            p[i], p[i + 1], p[i + 2], p[i + 3] = rgb[0], rgb[1], rgb[2], 255
            return
        da = p[i + 3] / 255.0
        oa = a + da * (1.0 - a)
        keep = da * (1.0 - a)
        p[i] = round((rgb[0] * a + p[i] * keep) / oa)
        p[i + 1] = round((rgb[1] * a + p[i + 1] * keep) / oa)
        p[i + 2] = round((rgb[2] * a + p[i + 2] * keep) / oa)
        p[i + 3] = round(oa * 255.0)

    def fill_span(self, y: int, x0: int, x1: int, rgb: RGB) -> None:
        """an opaque run of one row, written in one slice since most of a shape is solid."""
        if x1 <= x0:
            return
        self.px[(y * self.w + x0) * 4:(y * self.w + x1) * 4] = bytes((rgb[0], rgb[1], rgb[2], 255)) * (x1 - x0)

    def alpha_at(self, x: int, y: int) -> int:
        return self.px[(y * self.w + x) * 4 + 3]

    def png(self) -> bytes:
        stride = self.w * 4
        raw = b"".join(b"\x00" + bytes(self.px[y * stride:(y + 1) * stride]) for y in range(self.h))
        return encode_png(self.w, self.h, raw)


def encode_png(w: int, h: int, filtered_rows: bytes) -> bytes:
    """an 8 bit rgba png from rows that already carry their filter byte."""
    def chunk(kind: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body) & 0xffffffff)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(filtered_rows, 6)) + chunk(b"IEND", b""))


Radii = tuple[float, float, float, float]  # top left, top right, bottom right, bottom left


def rrect_distance(px: float, py: float, x0: float, y0: float, x1: float, y1: float, radii: Radii) -> float:
    """signed distance from a point to a rounded rectangle, negative inside."""
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    if py < cy:
        r = radii[0] if px < cx else radii[1]
    else:
        r = radii[3] if px < cx else radii[2]
    qx = abs(px - cx) - ((x1 - x0) / 2 - r)
    qy = abs(py - cy) - ((y1 - y0) / 2 - r)
    outside = math.hypot(max(qx, 0.0), max(qy, 0.0))
    return outside + min(max(qx, qy), 0.0) - r


def paint_rrect(r: Raster, box: tuple[float, float, float, float], radii: float | Radii,
                color: str | Stops, alpha: float = 1.0) -> None:
    """fills a rounded rectangle; color is one color or vertical gradient stops over the box."""
    x0, y0, x1, y1 = box
    rad: Radii = (radii, radii, radii, radii) if isinstance(radii, (int, float)) else radii
    shade = gradient(((0.0, color), (1.0, color))) if isinstance(color, str) else gradient(color)
    big = max(rad)
    height = max(y1 - y0, 1e-6)
    for y in range(max(0, math.floor(y0)), min(r.h, math.ceil(y1))):
        py = y + 0.5
        rgb = shade((py - y0) / height)
        # rows clear of the corners are solid between their two antialiased ends
        straight = y0 + big + 1 <= py <= y1 - big - 1
        if straight and alpha >= 1.0:
            left, right = math.ceil(x0 + 1), math.floor(x1 - 1)
            for x in list(range(max(0, math.floor(x0)), max(0, left))) + list(range(min(r.w, right), min(r.w, math.ceil(x1)))):
                cover = 0.5 - rrect_distance(x + 0.5, py, x0, y0, x1, y1, rad)
                r.blend(x, y, rgb, min(1.0, cover))
            r.fill_span(y, max(0, left), min(r.w, right), rgb)
            continue
        for x in range(max(0, math.floor(x0)), min(r.w, math.ceil(x1))):
            cover = 0.5 - rrect_distance(x + 0.5, py, x0, y0, x1, y1, rad)
            if cover > 0.0:
                r.blend(x, y, rgb, min(1.0, cover) * alpha)


def paint_strokes(r: Raster, segments: Sequence[tuple[float, float, float, float]], width: float, color: str,
                  alpha: float = 1.0) -> None:
    """round capped strokes, for checkmarks, chevrons and spinner spokes."""
    rgb = hex_rgb(color)
    half = width / 2
    xs = [v for s in segments for v in (s[0], s[2])]
    ys = [v for s in segments for v in (s[1], s[3])]
    for y in range(max(0, math.floor(min(ys) - half - 1)), min(r.h, math.ceil(max(ys) + half + 1))):
        for x in range(max(0, math.floor(min(xs) - half - 1)), min(r.w, math.ceil(max(xs) + half + 1))):
            px, py = x + 0.5, y + 0.5
            d = min(_segment_distance(px, py, *s) for s in segments) - half
            cover = 0.5 - d
            if cover > 0.0:
                r.blend(x, y, rgb, min(1.0, cover) * alpha)


def _segment_distance(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> float:
    dx, dy = bx - ax, by - ay
    length = dx * dx + dy * dy
    t = 0.0 if length == 0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / length))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def paint_inside(r: Raster, inside: Callable[[float, float], bool], color: str | Stops, top: float, bottom: float,
                 samples: int = 4) -> None:
    """fills any shape by supersampling a point test; only for small shapes such as the back button."""
    shade = gradient(((0.0, color), (1.0, color))) if isinstance(color, str) else gradient(color)
    step = 1.0 / samples
    offsets = [(i + 0.5) * step for i in range(samples)]
    total = samples * samples
    for y in range(r.h):
        rgb = shade((y + 0.5 - top) / max(bottom - top, 1e-6))
        for x in range(r.w):
            hits = sum(1 for oy in offsets for ox in offsets if inside(x + ox, y + oy))
            if hits:
                r.blend(x, y, rgb, hits / total)


def back_shape(x0: float, y0: float, x1: float, y1: float, arrow: float, rad: float) -> Callable[[float, float], bool]:
    """the back button: a rounded rectangle whose left end is a point."""
    mid = (y0 + y1) / 2
    half = (y1 - y0) / 2

    def inside(px: float, py: float) -> bool:
        if px >= x0 + arrow:
            return rrect_distance(px, py, x0 + arrow - rad - 1, y0, x1, y1, (0, rad, rad, 0)) <= 0
        return px >= x0 and abs(py - mid) <= (px - x0) * half / arrow
    return inside


def linen_tile(size: int, seed: int = 5) -> list[list[RGB]]:
    """a seamless tile of the Setup Assistant's grey linen: fibres along both axes over fine grain."""
    rnd = random.Random(seed)
    rows = [rnd.gauss(0, 2.2) for _ in range(size)]
    cols = [rnd.gauss(0, 2.2) for _ in range(size)]
    # short brighter threads, wrapped around the edges so tiles meet without a seam
    threads: dict[tuple[int, int], float] = {}
    for _ in range(size * 2):
        x, y, n = rnd.randrange(size), rnd.randrange(size), rnd.randrange(3, 14)
        bump = rnd.uniform(2.0, 5.0)
        horizontal = rnd.random() < 0.5
        for k in range(n):
            key = ((x + k) % size, y) if horizontal else (x, (y + k) % size)
            threads[key] = threads.get(key, 0.0) + bump
    out: list[list[RGB]] = []
    for y in range(size):
        line: list[RGB] = []
        for x in range(size):
            v = 82.0 + rows[y] + cols[x] + rnd.uniform(-3.5, 3.5) + threads.get((x, y), 0.0)
            line.append((round(v), round(v + 1), round(v + 5)))
        out.append(line)
    return out


# the look: scale, fonts and cached images bound to one tk root


class Look:
    # the height of the window in points
    screen_h = SCREEN_H

    def __init__(self, root: Any, scale: float) -> None:
        import tkinter as tk
        from tkinter import font as tkfont
        self.tk = tk
        self.root = root
        self.scale = scale
        self.w, self.h = self.px(SCREEN_W), self.px(self.screen_h)
        self._images: dict[Any, Any] = {}
        families = set(tkfont.families(root))
        family = next((f for f in ("Helvetica Neue", "Helvetica", "Liberation Sans", "Arial", "Nimbus Sans",
                                   "DejaVu Sans") if f in families), "Helvetica")
        self._fonts: dict[tuple[float, bool, bool], Any] = {}
        self._family = family
        self._tkfont = tkfont

    def px(self, pt: float) -> int:
        return round(pt * self.scale)

    def font(self, size: float, bold: bool = False, underline: bool = False) -> Any:
        key = (size, bold, underline)
        if key not in self._fonts:
            # a negative size is in pixels, so text follows the layout scale and not the desktop's dpi
            self._fonts[key] = self._tkfont.Font(root=self.root, family=self._family, size=-self.px(size),
                                                 weight="bold" if bold else "normal", underline=underline)
        return self._fonts[key]

    def fit(self, text: str, font: Any, width: int, keep_end: bool = False) -> str:
        """the text cut with an ellipsis to fit width pixels; keep_end suits file names, whose end matters."""
        if width <= 0 or font.measure(text) <= width:
            return text

        def cut(n: int) -> str:
            return "…" + text[len(text) - n:] if keep_end else text[:n].rstrip() + "…"
        lo, hi = 0, len(text)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if font.measure(cut(mid)) <= width:
                lo = mid
            else:
                hi = mid - 1
        return cut(lo)

    # images

    def _photo_png(self, key: Any, make: Callable[[], Raster]) -> Any:
        if key not in self._images:
            data = base64.b64encode(make().png()).decode("ascii")
            self._images[key] = self.tk.PhotoImage(master=self.root, data=data, format="png")
        return self._images[key]

    def _photo_tiled(self, key: Any, w: int, h: int, rows: list[list[str]]) -> Any:
        """an opaque image of w by h tiled from a pattern; tk repeats it, so no pixel loop runs here."""
        if key not in self._images:
            img = self.tk.PhotoImage(master=self.root, width=w, height=h)
            data = " ".join("{" + " ".join(row) + "}" for row in rows)
            img.put(data, to=(0, 0, w, h))
            self._images[key] = img
        return self._images[key]

    def bar(self, style: str) -> Any:
        h = self.px(NAV_H)
        shade = gradient(BLUE_BAR if style == SETTINGS else BLACK_BAR)
        column = [hex_color(shade((y + 0.5) / h)) for y in range(h)]
        column[0] = "#d9dee5" if style == SETTINGS else "#98989a"
        column[-1] = "#2d3033" if style == SETTINGS else "#0b0b0c"
        return self._photo_tiled(("bar", style), self.w, h, [[c] for c in column])

    def bar_shadow(self) -> Any:
        """the soft shadow a black bar casts on the linen below it."""
        h = self.px(6)

        def make() -> Raster:
            r = Raster(1, h)
            for y in range(h):
                r.blend(0, y, (0, 0, 0), 0.45 * (1 - (y + 0.5) / h) ** 1.6)
            return r
        strip = self._photo_png(("shadow-strip", h), make)
        key = ("shadow", self.w, h)
        if key not in self._images:
            img = self.tk.PhotoImage(master=self.root, width=self.w, height=h)
            self.root.tk.call(img, "copy", strip, "-to", 0, 0, self.w, h)
            self._images[key] = img
        return self._images[key]

    def background(self, style: str, height: int) -> Any:
        """pinstripes or linen covering height pixels of scrolled content."""
        height = max(height, self.h)
        # rounded up so growing content rarely needs a new image
        height = -(-height // 256) * 256
        if style == SETTINGS:
            period, stripe = max(2, self.px(7)), max(1, self.px(2))
            row = [COLORS["stripe_a"]] * (period - stripe) + [COLORS["stripe_b"]] * stripe
            return self._photo_tiled(("stripes", height), self.w, height, [row])
        tile_key = ("linen-tile",)
        if tile_key not in self._images:
            size = 160
            tile = linen_tile(size)
            img = self.tk.PhotoImage(master=self.root, width=size, height=size)
            img.put(" ".join("{" + " ".join(hex_color(c) for c in line) + "}" for line in tile))
            self._images[tile_key] = img
        key = ("linen", height)
        if key not in self._images:
            img = self.tk.PhotoImage(master=self.root, width=self.w, height=height)
            self.root.tk.call(img, "copy", self._images[tile_key], "-to", 0, 0, self.w, height)
            self._images[key] = img
        return self._images[key]

    def group(self, w: int, h: int, linen: bool) -> Any:
        """the rounded white block behind a grouped table section."""
        def make() -> Raster:
            b = max(1.0, self.scale * 0.75)
            rad = self.px(8.5)
            r = Raster(w, h + 1)
            # a light line under the block, the emboss of the phone's tables
            paint_rrect(r, (0, 1, w, h + 1), rad, "#ffffff" if not linen else "#6b6c70", 0.8)
            paint_rrect(r, (0, 0, w, h), rad, COLORS["cell_border"] if not linen else "#3a3b3e")
            paint_rrect(r, (b, b, w - b, h - b), rad - b, COLORS["cell"])
            return r
        return self._photo_png(("group", w, h, linen), make)

    def selection(self, w: int, h: int, top: bool, bottom: bool) -> Any:
        """the blue highlight of a pressed cell, rounded only where the group is."""
        def make() -> Raster:
            r = Raster(w, h)
            rad = self.px(8.5) - 1
            paint_rrect(r, (0, 0, w, h), (rad if top else 0, rad if top else 0, rad if bottom else 0,
                                          rad if bottom else 0),
                        ((0.0, COLORS["select_top"]), (1.0, COLORS["select_bottom"])))
            return r
        return self._photo_png(("select", w, h, top, bottom), make)

    def bar_button(self, w: int, style: str, kind: str, pressed: bool) -> Any:
        """a navigation bar button; kind is back, plain or done (the blue one)."""
        h = self.px(30)

        def make() -> Raster:
            # border, then the four gloss stops: top, middle above the edge, middle below it, bottom
            if kind == "done":
                border, a, b_, c_, d = "#1c2b4f", "#7ca3f5", "#5686e9", "#2a66de", "#2463de"
            elif style == SETTINGS:
                border, a, b_, c_, d = "#2f3740", "#8aa1bf", "#5877a2", "#476999", "#4a6c9b"
            else:
                border, a, b_, c_, d = "#000000", "#5a5a5c", "#353537", "#202022", "#1b1b1d"
            fill: Stops = ((0.0, a), (0.5, b_), (0.5, c_), (1.0, d))
            if pressed:
                fill = darker(fill, 0.28)
            r = Raster(w, h + 1)
            b = max(1.0, self.scale * 0.75)
            rad = self.px(5)
            glow = "#9dacc0" if style == SETTINGS else "#4a4a4c"
            if kind == "back":
                arrow = self.px(11)
                paint_inside(r, back_shape(0, 1, w, h + 1, arrow, rad), glow, 0, h)
                paint_inside(r, back_shape(0, 0, w, h, arrow, rad), border, 0, h)
                paint_inside(r, back_shape(b * 1.6, b, w - b, h - b, arrow - b * 0.6, rad - b), fill, b, h - b)
            else:
                paint_rrect(r, (0, 1, w, h + 1), rad, glow)
                paint_rrect(r, (0, 0, w, h), rad, border)
                paint_rrect(r, (b, b, w - b, h - b), rad - b, fill)
            return r
        return self._photo_png(("barbutton", w, style, kind, pressed), make)

    def switch_track(self, on: bool) -> Any:
        w, h = self.px(77), self.px(27)

        def make() -> Raster:
            r = Raster(w, h)
            if on:
                border = "#2f6490"
                fill: Stops = ((0.0, "#105a99"), (0.22, "#007fea"), (0.5, "#007fea"), (0.5, "#218fec"),
                               (1.0, "#6eb5f2"))
            else:
                border = "#878787"
                fill = ((0.0, "#a5a5a5"), (0.22, "#eeeeee"), (0.5, "#eeeeee"), (0.5, "#fdfdfd"), (1.0, "#fdfdfd"))
            b = max(1.0, self.scale * 0.75)
            paint_rrect(r, (0, 0, w, h), h / 2, border)
            paint_rrect(r, (b, b, w - b, h - b), h / 2 - b, fill)
            return r
        return self._photo_png(("track", on, w), make)

    def switch_knob(self) -> Any:
        d = self.px(27)

        def make() -> Raster:
            r = Raster(d, d)
            b = max(1.0, self.scale * 0.75)
            paint_rrect(r, (0, 0, d, d), d / 2, "#6b6b6b")
            paint_rrect(r, (b, b, d - b, d - b), d / 2 - b, ((0.0, "#ffffff"), (0.5, "#ececec"), (1.0, "#e4e4e4")))
            return r
        return self._photo_png(("knob", d), make)

    def stroke(self, name: str, color: str) -> Any:
        """the small glyphs: chevron, checkmark."""
        if name == "chevron":
            w, h = self.px(10), self.px(14)
            segs = [(self.px(2.5), self.px(2.5), w - self.px(3), h / 2), (w - self.px(3), h / 2, self.px(2.5),
                                                                          h - self.px(2.5))]
            width = self.scale * 2.6
        else:
            w, h = self.px(16), self.px(16)
            segs = [(self.px(2), self.px(9), self.px(6), self.px(13.5)), (self.px(6), self.px(13.5),
                                                                           self.px(14), self.px(2))]
            width = self.scale * 2.6

        def make() -> Raster:
            r = Raster(w, h)
            paint_strokes(r, segs, width, color)
            return r
        return self._photo_png(("stroke", name, color), make)

    def spinner(self, frame: int, size: float, color: str) -> Any:
        """one of twelve frames of the activity indicator; spokes fade behind the leading one."""
        d = self.px(size)

        def make() -> Raster:
            r = Raster(d, d)
            c = d / 2
            for i in range(12):
                ang = math.pi * 2 * i / 12 - math.pi / 2
                age = (frame - i) % 12
                alpha = max(0.22, 1.0 - age / 9)
                x0, y0 = c + math.cos(ang) * d * 0.25, c + math.sin(ang) * d * 0.25
                x1, y1 = c + math.cos(ang) * d * 0.42, c + math.sin(ang) * d * 0.42
                paint_strokes(r, [(x0, y0, x1, y1)], d * 0.085, color, alpha)
            return r
        return self._photo_png(("spin", frame, d, color), make)

    def progress(self, w: int, fraction: float) -> Any:
        """the ios 5 progress bar: a grey groove and a glossy blue fill."""
        h = self.px(10)
        filled = round(max(0.0, min(1.0, fraction)) * w)

        def make() -> Raster:
            r = Raster(w, h)
            b = max(1.0, self.scale * 0.75)
            paint_rrect(r, (0, 0, w, h), h / 2, "#6f7378")
            paint_rrect(r, (b, b, w - b, h - b), h / 2 - b, ((0.0, "#bdbdbd"), (1.0, "#f4f4f4")))
            if filled >= h:
                paint_rrect(r, (0, 0, filled, h), h / 2, "#1d4f9e")
                paint_rrect(r, (b, b, filled - b, h - b), h / 2 - b,
                            ((0.0, "#8fb7f6"), (0.5, "#4b8af0"), (0.5, "#2f6fdb"), (1.0, "#3b7ae4")))
            return r
        return self._photo_png(("progress", w, filled), make)

    def slider(self, w: int, h: int) -> Any:
        """the dark well of the slide to set up control."""
        def make() -> Raster:
            r = Raster(w, h)
            rad = self.px(9)
            paint_rrect(r, (0, 0, w, h), rad, "#5d5e61")
            paint_rrect(r, (1, 1, w - 1, h - 1), rad - 1, ((0.0, "#060606"), (1.0, "#2a2a2c")))
            return r
        return self._photo_png(("slider", w, h), make)

    def bottom_bar(self, h: int) -> Any:
        """the glossy dark bar the phone puts behind its slider, letting a little linen through."""
        def make() -> Raster:
            r = Raster(self.w, h)
            paint_rrect(r, (0, 0, self.w, h), 0, ((0.0, "#585858"), (0.5, "#353535"), (0.5, "#1f1f1f"),
                                                  (1.0, "#1f1f1f")), 0.9)
            # a dark line and a light one under it make the bar's top edge
            line = max(1, round(self.scale * 0.7))
            paint_rrect(r, (0, 0, self.w, line), 0, "#262626")
            paint_rrect(r, (0, line, self.w, 2 * line), 0, "#707070", 0.8)
            return r
        return self._photo_png(("bottom-bar", self.w, h), make)

    def slider_knob(self, w: int, h: int) -> Any:
        def make() -> Raster:
            r = Raster(w, h)
            rad = self.px(7)
            paint_rrect(r, (0, 0, w, h), rad, "#6a6a6a")
            # the knob's gloss breaks at its middle, as the phone's does
            paint_rrect(r, (1, 1, w - 1, h - 1), rad - 1, ((0.0, "#f6f6f6"), (0.5, "#e2e2e2"), (0.5, "#d2d2d2"),
                                                           (1.0, "#bdbdbd")))
            # a block arrow: a square shaft and a triangle head, both in points from the knob's middle
            cx, cy = w / 2, h / 2
            pt = self.scale
            shaft, head, back, neck, tip = 5.5 * pt, 11.5 * pt, cx - 16 * pt, cx + 1 * pt, cx + 16 * pt

            def arrow(grow: float, dy: float = 0.0) -> Callable[[float, float], bool]:
                def inside(x: float, y: float) -> bool:
                    off = abs(y - dy - cy)
                    if back - grow <= x <= neck and off <= shaft + grow:
                        return True
                    reach = tip + grow * 2
                    return neck - grow <= x <= reach and off <= (head + grow) * (reach - x) / (reach - neck)
                return inside
            top, bottom = cy - head, cy + head
            # a light edge under the arrow presses it into the knob
            paint_inside(r, arrow(0.0, max(1.0, pt)), "#f4f4f4", top, bottom)
            paint_inside(r, arrow(max(1.0, pt * 0.8)), "#6f6f6f", top, bottom)
            paint_inside(r, arrow(0.0), ((0.0, "#b3b3b3"), (0.5, "#a4a4a4"), (0.5, "#909090"), (1.0, "#9c9c9c")),
                         top, bottom)
            return r
        return self._photo_png(("slider-knob", w, h), make)

    def dim(self) -> Any:
        """the veil over a screen while an alert is up."""
        key = ("dim", self.w, self.h)
        if key not in self._images:
            row = b"\x00" + bytes((0, 0, 0, DIM_ALPHA)) * self.w
            data = base64.b64encode(encode_png(self.w, self.h, row * self.h)).decode("ascii")
            self._images[key] = self.tk.PhotoImage(master=self.root, data=data, format="png")
        return self._images[key]

    def alert_box(self, w: int, h: int) -> Any:
        def make() -> Raster:
            r = Raster(w, h)
            rad = self.px(9)
            b = max(1.5, self.scale * 1.2)
            paint_rrect(r, (0, 0, w, h), rad, "#000000", 0.35)
            paint_rrect(r, (1, 1, w - 1, h - 1), rad, "#e9ebf0", 0.95)
            paint_rrect(r, (1 + b, 1 + b, w - 1 - b, h - 1 - b), rad - b, "#0f1e47", 0.92)
            # the curved gloss over the title
            gloss = self.px(34)
            cx = w / 2
            for y in range(int(1 + b), int(1 + b + gloss)):
                for x in range(int(1 + b), int(w - 1 - b)):
                    edge = gloss * (0.55 + 0.45 * (1 - ((x - cx) / (w / 2)) ** 2))
                    if y < edge and rrect_distance(x + 0.5, y + 0.5, 1 + b, 1 + b, w - 1 - b, h - 1 - b,
                                                   (rad - b,) * 4) < -0.5:
                        t = y / edge
                        r.blend(x, y, mix((0x9b, 0xa1, 0xb3), (0x4a, 0x55, 0x72), t), 0.75)
            return r
        return self._photo_png(("alert", w, h), make)

    def alert_button(self, w: int, preferred: bool, pressed: bool) -> Any:
        h = self.px(43)

        def make() -> Raster:
            r = Raster(w, h)
            rad = self.px(5)
            fill: Stops = ((0.0, "#a3a9b8"), (0.5, "#3a4769"), (0.5, "#14234c"), (1.0, "#28355a"))
            if preferred:
                fill = ((0.0, "#b7bdcb"), (0.5, "#56628a"), (0.5, "#2c3d6c"), (1.0, "#43517a"))
            if pressed:
                fill = darker(fill, 0.35)
            b = max(1.0, self.scale * 0.75)
            paint_rrect(r, (0, 0, w, h), rad, "#060c1c")
            paint_rrect(r, (b, b, w - b, h - b), rad - b, fill)
            return r
        return self._photo_png(("alertbtn", w, preferred, pressed), make)

    def set_up_phone(self) -> Any:
        """the white phone with four ticked rows from the phone's Thank You screen."""
        w, h = self.px(104), self.px(198)

        def make() -> Raster:
            r = Raster(w, h)
            s = self.scale
            paint_rrect(r, (0, 1.5 * s, w, h), 17 * s, "#3c3d40", 0.6)
            paint_rrect(r, (0, 0, w, h - 1.5 * s), 17 * s, ((0.0, "#ffffff"), (1.0, "#dcdcde")))
            screen = (11 * s, 30 * s, w - 11 * s, h - 40 * s)
            paint_rrect(r, screen, 1.5 * s, "#5a5b5f")
            paint_rrect(r, (screen[0] + 1.5 * s, screen[1] + 1.5 * s, screen[2] - 1.5 * s, screen[3] - 1.5 * s),
                        0, ((0.0, "#8e8f94"), (1.0, "#77787c")))
            cx = w / 2
            paint_rrect(r, (cx - 9 * s, h - 30 * s, cx + 9 * s, h - 12 * s), 9 * s, "#6f7074")
            paint_rrect(r, (cx - 7 * s, h - 28 * s, cx + 7 * s, h - 14 * s), 7 * s, "#ffffff")
            for i in range(4):
                y = screen[1] + (18 + i * 29) * s
                x = screen[0] + 13 * s
                paint_rrect(r, (x - 8 * s, y - 8 * s, x + 8 * s, y + 8 * s), 8 * s, "#ffffff")
                paint_strokes(r, [(x - 4 * s, y + 0.5 * s, x - 1.2 * s, y + 3.6 * s),
                                  (x - 1.2 * s, y + 3.6 * s, x + 4.2 * s, y - 4 * s)], 1.8 * s, "#6b6c70")
                paint_rrect(r, (x + 14 * s, y - 5 * s, screen[2] - 8 * s, y - 1.5 * s), 1.5 * s, "#d6d6d8")
                paint_rrect(r, (x + 14 * s, y + 1.5 * s, screen[2] - 25 * s, y + 5 * s), 1.5 * s, "#c4c4c6")
            return r
        return self._photo_png(("set-up-phone", w, h), make)

    def raw_png(self, key: Any, png: bytes) -> Any:
        if key not in self._images:
            self._images[key] = self.tk.PhotoImage(master=self.root, data=base64.b64encode(png).decode("ascii"),
                                                   format="png")
        return self._images[key]


def pick_scale(screen_height: int) -> float:
    """1.5 times the points of the tallest phone fits a 1080 line screen with room for the title bar."""
    env = os.environ.get("FOURSCORE_UI_SCALE")
    if env:
        try:
            value = float(env)
        except ValueError:
            value = 0.0
        if 1.0 <= value <= 3.0:
            return value
    if screen_height >= 1400:
        return 2.0
    return 1.5 if screen_height >= 960 else 1.25


# screens


@dataclass
class Entry:
    """a text field inside a cell; the window keeps one tk entry per key across redraws."""
    key: str
    value: str
    on_change: Callable[[str], None]
    enabled: bool = True


@dataclass
class Cell:
    label: str = ""
    value: str = ""
    subtitle: str = ""
    subtitle_color: str = ""
    # chevron, check, switch, spinner, or nothing
    accessory: str = ""
    on: bool = False
    action: Callable[[], None] | None = None
    enabled: bool = True
    # a checked choice shows its label in the value blue, as the phone does
    chosen: bool = False
    centered: bool = False
    destructive: bool = False
    entry: Entry | None = None
    progress: float | None = None
    height: float = 0.0


@dataclass
class BarButton:
    label: str
    action: Callable[[], None]
    kind: str = "plain"
    enabled: bool = True


@dataclass
class AlertButton:
    label: str
    action: Callable[[], None] | None = None
    preferred: bool = False


@dataclass
class Alert:
    title: str
    message: str
    buttons: list[AlertButton]


@dataclass
class _Hit:
    key: Any
    box: tuple[float, float, float, float]
    action: Callable[[], None] | None
    drag: Callable[[float, bool], None] | None = None


class Screen:
    """one page of the navigation stack; subclasses fill content and may set bar buttons."""

    style = SETTINGS
    title = ""
    # the first Setup screen has no bar, only linen
    has_bar = True

    def __init__(self) -> None:
        self.app: App | None = None
        # how it is drawn; a screen without one takes that of the screen it is opened from
        self.theme: Theme | None = None

    def content(self, form: Form) -> None:
        raise NotImplementedError

    def right_button(self) -> BarButton | None:
        return None

    def left_button(self) -> BarButton | None:
        """the back button by default; a screen that must not be left returns None."""
        app = self.app
        if app is None or len(app.stack) < 2 or app.stack[-1] is not self:
            return None
        previous = app.stack[-2]
        label = "Back" if self.style == SETUP else (previous.title or "Back")
        return BarButton(label, app.pop, kind="back")

    def on_return(self) -> None:
        right = self.right_button()
        if right is not None and right.enabled:
            right.action()

    def on_escape(self) -> None:
        left = self.left_button()
        if left is not None and left.enabled:
            left.action()

    def on_arrow(self, step: int) -> None:
        """the left (-1) and right (1) keys."""

    def on_hover(self, x: float, y: float) -> None:
        """the pointer moved over the page, in points from the window's top left corner."""

    def shown(self) -> None:
        """called once the screen is on top."""

    def refresh(self) -> None:
        if self.app is not None:
            self.app.redraw(self)


class _View:
    """one screen's place in the window: its drawn items carry tag, and dx and scroll say where they sit.

    every screen draws into the app's two shared canvases. a slide or a scroll moves the
    tagged items inside a canvas rather than moving windows, so each frame paints whole."""

    def __init__(self, app: App, screen: Screen, tag: str) -> None:
        self.app, self.screen, self.tag = app, screen, tag
        self.theme = screen.theme or app.theme
        self.look = app.look_for(self.theme)
        self.dx = 0.0
        self.scroll = 0
        self.visible = False
        self.content_h = 0
        self.entries: dict[str, Any] = {}
        self.entry_change: dict[str, Callable[[str], None]] = {}
        self.widgets: dict[str, Any] = {}
        # canvas window items by key, kept across redraws so a field is never unmapped and mapped again
        self.windows: dict[str, int] = {}
        self.used: set[str] = set()
        self.slider_offset = 0.0
        # the shadow item under a black bar, which stays put while the page scrolls
        self.shade = 0
        self.hits: list[tuple[str, _Hit]] = []
        self.pressed: Any = None
        self.alert: Alert | None = None
        self._press: tuple[str, _Hit, float, float] | None = None
        self._scrolling = False
        self._last_y = 0

    def visible_h(self) -> int:
        """the page's height in pixels; the window can be taller while another screen slides in."""
        return self.look.h - self.look.px(NAV_H)

    def max_scroll(self) -> int:
        return max(0, self.content_h - self.visible_h())

    def scroll_to(self, value: int) -> None:
        value = max(0, min(self.max_scroll(), value))
        if value != self.scroll:
            self.app.body.move(self.tag, 0, self.scroll - value)
            self.scroll = value

    def scroll_by(self, units: int) -> None:
        if self.alert is None:
            self.scroll_to(self.scroll + units * self.look.px(10))

    def _point(self, where: str, e: Any) -> tuple[float, float]:
        return e.x - self.dx, e.y + (self.scroll if where == "body" else 0)

    def _find(self, where: str, x: float, y: float) -> _Hit | None:
        # the last drawn hit wins, so an alert's buttons sit over the cells below them
        for w, hit in reversed(self.hits):
            if self.alert is not None and not (isinstance(hit.key, tuple) and hit.key[:1] == ("alert",)):
                continue
            x0, y0, x1, y1 = hit.box
            if w == where and x0 <= x < x1 and y0 <= y < y1:
                return hit
        return None

    def on_press(self, where: str, e: Any) -> None:
        x, y = self._point(where, e)
        hit = self._find(where, x, y)
        self._scrolling = False
        self._last_y = e.y
        if hit is None:
            # a press on empty space can still drag the page
            self._press = (where, _Hit(None, (0, 0, 0, 0), None), x, y)
            return
        self._press = (where, hit, x, y)
        if hit.action is not None or hit.drag is not None:
            self.pressed = hit.key
            self.app.redraw(self.screen)

    def on_motion(self, where: str, e: Any) -> None:
        if self._press is None:
            return
        pw, hit, x0, y0 = self._press
        x, y = self._point(where, e)
        if hit.drag is not None:
            hit.drag(x - x0, False)
            return
        if not self._scrolling and where == "body" and abs(y - y0) > DRAG_SLOP and self.alert is None:
            self._scrolling = True
            if self.pressed is not None:
                self.pressed = None
                self.app.redraw(self.screen)
        if self._scrolling:
            self.scroll_to(self.scroll - (e.y - self._last_y))
        self._last_y = e.y

    def on_release(self, where: str, e: Any) -> None:
        press, self._press = self._press, None
        was_pressed, self.pressed = self.pressed, None
        if press is None:
            return
        pw, hit, x0, y0 = press
        x, y = self._point(where, e)
        if hit.drag is not None:
            hit.drag(x - x0, True)
            self.app.redraw(self.screen)
            return
        if was_pressed is not None:
            self.app.redraw(self.screen)
        if self._scrolling or hit.action is None:
            return
        again = self._find(where, x, y)
        if again is not None and again.key == hit.key:
            hit.action()


def _browse(url: str) -> None:
    webbrowser.open(url)


class Form:
    """lays out one screen's content top to bottom in points; every call draws at once."""

    def __init__(self, app: App, view: _View) -> None:
        self.app, self.view = app, view
        self.look = view.look
        self.colors = view.theme.colors
        self.c: Any = app.body
        self.style = view.screen.style
        self.y = 0.0
        self._n = 0
        self.width = SCREEN_W

    def _key(self, kind: str) -> tuple[str, int]:
        self._n += 1
        return (kind, self._n)

    def _px(self, pt: float) -> int:
        return self.look.px(pt)

    def text(self, x: float, y: float, text: str, font: Any, fill: str, anchor: str = "nw", width: float = 0,
             justify: str = "left", shadow: str = "", shadow_dy: float = 1.0) -> int:
        """canvas text with the one pixel emboss the phone gives text on textured backgrounds."""
        opts: dict[str, Any] = {"anchor": anchor, "font": font, "justify": justify}
        if width:
            opts["width"] = width
        if shadow:
            self.c.create_text(x, y + max(1, round(shadow_dy * self.look.scale * 0.7)) * (1 if shadow_dy > 0 else -1),
                               text=text, fill=shadow, **opts)
        return int(self.c.create_text(x, y, text=text, fill=fill, **opts))

    def _bottom(self, item: int) -> float:
        box = self.c.bbox(item)
        return (box[3] if box else self._px(self.y)) / self.look.scale

    def gap(self, pt: float) -> None:
        self.y += pt

    def paragraph(self, text: str, size: float = 16, bold: bool = False, color: str = "") -> None:
        if self.style == SETUP:
            fill, shadow, dy = color or COLORS["linen_text"], COLORS["linen_shadow"], -1.0
        else:
            fill, shadow, dy = color or COLORS["header"], "#ffffff", 1.0
        item = self.text(self._px(SCREEN_W / 2), self._px(self.y), text, self.look.font(size, bold), fill, "n",
                         width=self._px(SCREEN_W - 40), justify="center", shadow=shadow, shadow_dy=dy)
        self.y = self._bottom(item) + 2

    def big_title(self, text: str) -> None:
        """the large embossed word of the phone's first Setup screen."""
        font = self.look.font(64, True)
        while font.measure(text) > self._px(SCREEN_W - 30) and font.cget("size") < -self._px(30):
            font = self.look.font(-font.cget("size") / self.look.scale - 2, True)
        x, y = self._px(SCREEN_W / 2), self._px(self.y)
        self.c.create_text(x, y + self._px(2), text=text, font=font, fill="#2b2c30", anchor="n")
        self.c.create_text(x, y - 1, text=text, font=font, fill="#f2f2f4", anchor="n")
        self.y += 80

    def header(self, text: str) -> None:
        self.y += 6
        if self.style == SETUP:
            fill, shadow, dy = COLORS["linen_header"], COLORS["linen_shadow"], -1.0
        else:
            fill, shadow, dy = COLORS["header"], "#ffffff", 1.0
        item = self.text(self._px(GROUP_INSET + 9), self._px(self.y), text, self.look.font(17, True), fill,
                         width=self._px(SCREEN_W - 40), shadow=shadow, shadow_dy=dy)
        self.y = self._bottom(item) + 7

    def footer(self, text: str, color: str = "") -> None:
        self.y -= 2
        self.paragraph(text, size=15, color=color)
        self.y += 6

    @staticmethod
    def opener(action: Callable[[], None] | str) -> Callable[[], None]:
        """what a link does; a plain address opens in the browser."""
        if isinstance(action, str):
            return functools.partial(_browse, action)
        return action

    def link(self, text: str, action: Callable[[], None] | str) -> None:
        go = self.opener(action)
        key = self._key("link")
        pressed = self.view.pressed == key
        fill = "#ffffff" if self.style == SETUP else COLORS["value"]
        if pressed:
            fill = "#9fb7e8"
        shadow = COLORS["linen_shadow"] if self.style == SETUP else "#ffffff"
        item = self.text(self._px(SCREEN_W / 2), self._px(self.y), text, self.look.font(15, True, underline=True),
                         fill, "n", shadow=shadow, shadow_dy=-1.0 if self.style == SETUP else 1.0)
        box = self.c.bbox(item)
        if box:
            self.view.hits.append(("body", _Hit(key, (box[0] - 6, box[1] - 6, box[2] + 6, box[3] + 6), go)))
        self.y = self._bottom(item) + 10

    def group(self, cells: Sequence[Cell]) -> None:
        if not cells:
            return
        look, c = self.look, self.c
        x0, x1 = self._px(GROUP_INSET), self._px(SCREEN_W - GROUP_INSET)
        heights = [cell.height or (ROW_H + (16 if cell.subtitle else 0) + (10 if cell.progress is not None else 0))
                   for cell in cells]
        top = self._px(self.y)
        bottoms = []
        acc = top
        for h in heights:
            acc += self._px(h)
            bottoms.append(acc)
        total = bottoms[-1] - top
        c.create_image(x0, top, image=look.group(x1 - x0, total, self.style == SETUP), anchor="nw")
        y = top
        for i, (cell, bottom) in enumerate(zip(cells, bottoms)):
            if i:
                c.create_line(x0 + 1, y, x1 - 1, y, fill=COLORS["separator"])
                c.create_line(x0 + 1, y + 1, x1 - 1, y + 1, fill=COLORS["separator_light"])
            self._cell(cell, x0, y, x1, bottom, i == 0, i == len(cells) - 1)
            y = bottom
        self.y = bottom / look.scale + 10

    def _cell(self, cell: Cell, x0: int, y0: int, x1: int, y1: int, first: bool, last: bool) -> None:
        look, c, view = self.look, self.c, self.view
        key = self._key("cell")
        tappable = cell.enabled and cell.action is not None and cell.accessory != "switch" and cell.entry is None
        lit = tappable and view.pressed == key
        if lit:
            inset = max(1, round(look.scale * 0.75))
            c.create_image(x0 + inset, y0 + (inset if first else 1),
                           image=look.selection(x1 - x0 - 2 * inset, y1 - y0 - (inset if first else 1)
                                                - (inset if last else 0), first, last), anchor="nw")
        pad = self._px(CELL_PAD)
        right = x1 - pad
        mid = (y0 + y1) / 2
        # accessory, from the right edge in
        if cell.accessory == "chevron":
            img = look.stroke("chevron", "#ffffff" if lit else COLORS["chevron"])
            c.create_image(right, mid, image=img, anchor="e")
            right -= img.width() + self._px(8)
        elif cell.accessory == "check" and cell.on:
            img = look.stroke("check", "#ffffff" if lit else COLORS["value"])
            c.create_image(right, mid, image=img, anchor="e")
            right -= img.width() + self._px(8)
        elif cell.accessory == "spinner":
            img = look.spinner(self.app.spin_frame, 20, "#7f7f7f")
            c.create_image(right, mid, image=img, anchor="e", tags=("spinner", "spin:20:#7f7f7f"))
            right -= img.width() + self._px(8)
        elif cell.accessory == "switch":
            right = self._switch(cell, right, mid) - self._px(8)
        if cell.destructive:
            label_color = COLORS["bad"]
        elif not cell.enabled:
            label_color = COLORS["disabled"]
        elif cell.chosen:
            label_color = COLORS["value"]
        else:
            label_color = COLORS["label"]
        if lit:
            label_color = "#ffffff"
        bold = look.font(17, True)
        regular = look.font(17)
        text_top = y0 + self._px(11) if (cell.subtitle or cell.progress is not None) else mid
        anchor = "w" if text_top == mid else "nw"
        if cell.centered:
            c.create_text((x0 + x1) / 2, mid, text=look.fit(cell.label, bold, x1 - x0 - 2 * pad), font=bold,
                          fill=label_color, anchor="center")
        elif cell.entry is not None:
            label_w = bold.measure(cell.label) if cell.label else 0
            if cell.label:
                c.create_text(x0 + pad, mid, text=cell.label, font=bold, fill=label_color, anchor="w")
            left = x0 + pad + (label_w + self._px(12) if cell.label else 0)
            self._entry(cell.entry, left, mid, right)
        else:
            value_w = 0
            if cell.value:
                value_font = regular
                value = look.fit(cell.value, value_font, (right - x0) // 2)
                value_w = value_font.measure(value) + self._px(8)
                c.create_text(right, mid if anchor == "w" else text_top, text=value, font=value_font,
                              fill="#ffffff" if lit else COLORS["value"], anchor="e" if anchor == "w" else "ne")
            label = look.fit(cell.label, bold, right - value_w - x0 - pad, keep_end=cell.subtitle != "")
            c.create_text(x0 + pad, text_top, text=label, font=bold, fill=label_color, anchor=anchor)
            if cell.subtitle:
                small = look.font(13)
                sub = look.fit(cell.subtitle, small, right - x0 - pad)
                color = "#ffffff" if lit else (cell.subtitle_color or COLORS["subtitle"])
                c.create_text(x0 + pad, text_top + self._px(22), text=sub, font=small, fill=color, anchor="nw")
            if cell.progress is not None:
                w = right - x0 - pad
                c.create_image(x0 + pad, y1 - self._px(13), image=look.progress(w, cell.progress), anchor="nw")
        if tappable:
            view.hits.append(("body", _Hit(key, (x0, y0, x1, y1), cell.action)))

    def _switch(self, cell: Cell, right: int, mid: float) -> int:
        look, c = self.look, self.c
        track = look.switch_track(cell.on)
        knob = look.switch_knob()
        left: int = right - track.width()
        c.create_image(left, mid, image=track, anchor="w")
        w, kw = track.width(), knob.width()
        font = look.font(17, True)
        if cell.on:
            c.create_text(left + (w - kw) / 2 + self._px(1), mid - 1, text="ON", font=font, fill="#ffffff")
            c.create_image(left + w - kw, mid, image=knob, anchor="w")
        else:
            c.create_text(left + kw + (w - kw) / 2 - self._px(1), mid, text="OFF", font=font, fill="#7f7f7f")
            c.create_image(left, mid, image=knob, anchor="w")
        if cell.enabled and cell.action is not None:
            key = self._key("switch")
            self.view.hits.append(("body", _Hit(key, (left - 4, mid - track.height() / 2 - 6, right + 4,
                                                      mid + track.height() / 2 + 6), cell.action)))
        return left

    def _entry(self, field_: Entry, left: float, mid: float, right: float) -> None:
        tk = self.app.tk
        view, look = self.view, self.look
        widget = view.entries.get(field_.key)
        if widget is None:
            var = tk.StringVar(master=self.app.root, value=field_.value)
            widget = tk.Entry(self.c, textvariable=var, relief="flat", borderwidth=0, highlightthickness=0,
                              background=self.colors["cell"], foreground=self.colors["value"], font=look.font(17),
                              insertbackground=self.colors["value"], disabledbackground=self.colors["cell"],
                              disabledforeground=self.colors["disabled"])
            widget.var = var
            widget.syncing = False

            def changed(*_: Any, w: Any = widget, f: Entry = field_) -> None:
                if not w.syncing:
                    view.entry_change[f.key](w.var.get())
            var.trace_add("write", changed)
            view.entries[field_.key] = widget
        view.entry_change[field_.key] = field_.on_change
        if widget.var.get() != field_.value:
            # the model changed the text (a lookup filled it); writing it must not count as typing
            widget.syncing = True
            widget.var.set(field_.value)
            widget.syncing = False
        under = view.alert is not None
        # a canvas window always draws over the veil, so under an alert the field takes the veiled colors
        # itself; taking it away instead would bare the canvas for a moment
        text_color = self.colors["value"] if field_.enabled else self.colors["disabled"]
        widget.configure(state="normal" if field_.enabled and not under else "disabled",
                         disabledbackground=dimmed(self.colors["cell"]) if under else self.colors["cell"],
                         disabledforeground=dimmed(text_color) if under else self.colors["disabled"])
        if under:
            # stands in for the field should the alert box cover it, since then the field must go
            self.c.create_text(left + 1, mid, text=field_.value, font=look.font(17), fill=text_color, anchor="w")
        self._window("entry:" + field_.key, widget, left, mid, "w", max(10, right - left), self._px(26))

    def _window(self, key: str, widget: Any, x: float, y: float, anchor: str, w: float, h: float) -> None:
        """places a widget, reusing its canvas window from the last drawing so it never blinks."""
        view = self.view
        view.used.add(key)
        item = view.windows.get(key)
        if item is None:
            view.windows[key] = int(self.c.create_window(x, y, window=widget, anchor=anchor, width=w, height=h))
            return
        self.c.coords(item, x, y)
        self.c.itemconfigure(item, anchor=anchor, width=w, height=h)

    def button(self, label: str, action: Callable[[], None], enabled: bool = True) -> None:
        """the wide white button at the end of the phone's Setup screens."""
        self.group([Cell(label=label, action=action if enabled else None, enabled=enabled, centered=True,
                         height=46)])

    def progress(self, fraction: float, width: float = SCREEN_W - 40) -> None:
        img = self.look.progress(self._px(width), fraction)
        self.c.create_image(self._px(SCREEN_W / 2), self._px(self.y), image=img, anchor="n")
        self.y += 20

    def spinner(self) -> None:
        look = self.look
        color = "#ffffff" if self.style == SETUP else "#7f7f7f"
        img = look.spinner(self.app.spin_frame, 37, color)
        self.c.create_image(look.px(SCREEN_W / 2), look.px(self.y), image=img, anchor="n",
                            tags=("spinner", f"spin:37:{color}"))
        self.y += 37 + 12

    def image(self, img: Any) -> None:
        self.c.create_image(self._px(SCREEN_W / 2), self._px(self.y), image=img, anchor="n")
        self.y += img.height() / self.look.scale + 10

    def widget(self, key: str, make: Callable[[Any], Any], height: float) -> Any:
        """a tk widget kept across redraws, such as the build log."""
        widget = self.view.widgets.get(key)
        if widget is None:
            widget = make(self.c)
            self.view.widgets[key] = widget
        if self.view.alert is not None:
            self.y += height + 10
            return widget
        self._window("widget:" + key, widget, self._px(GROUP_INSET), self._px(self.y), "nw",
                     self._px(SCREEN_W - 2 * GROUP_INSET), self._px(height))
        self.y += height + 10
        return widget

    def welcome(self, title: str, text: str, label: str, done: Callable[[], None]) -> None:
        """the phone's first Setup screen: a large word, a line, and the slide to set up control."""
        self.gap(130)
        self.big_title(title)
        self.paragraph(text, 18)
        # the slider sits across the bar's gloss break, which is halfway down it
        self.bottom_bar(BOTTOM_BAR)
        self.gap((BOTTOM_BAR - SLIDER_H) / 2)
        self.slider(label, done)
        # the page ends at the window's bottom, so there is nothing to scroll
        self.y = SCREEN_H - NAV_H - 10

    def bottom_bar(self, height: float) -> None:
        """the phone's dark bar along the bottom of the window; what follows is laid on it."""
        self.y = SCREEN_H - NAV_H - height
        self.c.create_image(0, self._px(self.y), image=self.look.bottom_bar(self._px(height)), anchor="nw")

    def slider(self, label: str, done: Callable[[], None]) -> None:
        """the slide to set up control; dragging the knob to the end runs done."""
        look, c, view = self.look, self.c, self.view
        x0, w, h = self._px(20), self._px(SCREEN_W - 40), self._px(SLIDER_H)
        top = self._px(self.y)
        c.create_image(x0, top, image=look.slider(w, h), anchor="nw")
        kw, kh = self._px(58), h - self._px(8)
        key = ("slider",)
        offset = view.slider_offset
        travel = w - kw - self._px(8)
        offset = max(0.0, min(travel, offset))
        fade = max(0.0, 1 - offset / max(travel * 0.5, 1))
        if fade > 0:
            gray = hex_color(mix((0x3a, 0x3a, 0x3c), (0xb9, 0xb9, 0xbb), fade))
            c.create_text(x0 + kw + (w - kw) / 2, top + h / 2, text=label, font=look.font(22), fill=gray)
        c.create_image(x0 + self._px(4) + offset, top + self._px(4), image=look.slider_knob(kw, kh), anchor="nw")

        def drag(dx: float, released: bool) -> None:
            if released:
                if dx >= travel * 0.9:
                    view.slider_offset = 0.0
                    done()
                    return
                self.app.spring_back(view, dx)
                return
            view.slider_offset = max(0.0, dx)
            self.app.redraw(view.screen)
        knob_box = (x0, top, x0 + self._px(8) + kw + offset, top + h)
        view.hits.append(("body", _Hit(key, knob_box, None, drag)))
        self.y += SLIDER_H + 12


class Theme:
    """how the screens look; this one is ios 5's."""

    colors = COLORS
    log_colors = LOG_COLORS
    look: type[Look] = Look
    form: type[Form] = Form

    def top_gap(self, style: str) -> float:
        """the space in points between the bar and what a screen draws first."""
        return 14 if style == SETTINGS else 10

    def draw_bar(self, app: App, view: _View, screen: Screen) -> None:
        app.bar.create_image(0, 0, image=view.look.bar(screen.style), anchor="nw")
        self.bar_items(app, view, screen)

    def bar_shadow(self, app: App, view: _View, screen: Screen) -> int:
        """what the bar casts on the page, as a canvas item that stays put while the page scrolls; 0 for none."""
        if screen.style != SETUP:
            return 0
        return int(app.body.create_image(0, 0, image=view.look.bar_shadow(), anchor="nw"))

    def tick(self, app: App, view: _View) -> None:
        """called on every turn of the spinner, for other things that move by themselves."""

    def bar_items(self, app: App, view: _View, screen: Screen) -> None:
        """the title and the buttons."""
        look, bar = view.look, app.bar
        mid = look.px(NAV_H) / 2
        shadow = "#4a5566" if screen.style == SETTINGS else "#0a0a0a"
        left, right = screen.left_button(), screen.right_button()
        reserve = 0
        for button, side in ((left, "left"), (right, "right")):
            if button is None:
                continue
            font = look.font(12.5, True)
            text_w = font.measure(button.label)
            w = text_w + look.px(20) + (look.px(8) if button.kind == "back" else 0)
            w = max(w, look.px(50))
            x = look.px(5) if side == "left" else look.w - look.px(5) - w
            key = ("bar", side)
            pressed = view.pressed == key and button.enabled
            kind = button.kind if (button.enabled or button.kind != "done") else "plain"
            img = look.bar_button(w, screen.style, kind, pressed)
            bar.create_image(x, mid - look.px(15), image=img, anchor="nw")
            text_x = x + w / 2 + (look.px(4) if button.kind == "back" else 0)
            color = "#ffffff" if button.enabled else "#7a7a7c"
            if button.enabled:
                bar.create_text(text_x, mid - 1, text=button.label, font=font, fill="#1a1a1a" if screen.style == SETUP
                                else "#3c4a5e")
            bar.create_text(text_x, mid, text=button.label, font=font, fill=color)
            if button.enabled:
                view.hits.append(("bar", _Hit(key, (x, 0, x + w, look.px(NAV_H)), button.action)))
            reserve = max(reserve, w + look.px(10))
        title_font = look.font(20, True)
        title = look.fit(screen.title, title_font, look.w - 2 * reserve - look.px(8))
        bar.create_text(look.w / 2, mid - 1, text=title, font=title_font, fill=shadow)
        bar.create_text(look.w / 2, mid, text=title, font=title_font, fill="#ffffff")

    def draw_alert(self, app: App, view: _View) -> None:
        look, body, bar = view.look, app.body, app.bar
        alert = view.alert
        assert alert is not None
        top = view.scroll
        bar.create_image(0, 0, image=look.dim(), anchor="nw")
        body.create_image(0, top, image=look.dim(), anchor="nw")
        w = look.px(284)
        inner = w - look.px(32)
        title_font, msg_font = look.font(18, True), look.font(16)
        # measured with throwaway items, since the box must be drawn before its text
        probe_t = body.create_text(0, 0, text=alert.title, font=title_font, width=inner, anchor="nw")
        probe_m = body.create_text(0, 0, text=alert.message, font=msg_font, width=inner, anchor="nw")
        th = body.bbox(probe_t)[3] if alert.title else 0
        mh = body.bbox(probe_m)[3] if alert.message else 0
        body.delete(probe_t, probe_m)
        rows = 1 if len(alert.buttons) <= 2 else len(alert.buttons)
        bh = look.px(43)
        h = look.px(20) + th + look.px(8) + mh + look.px(18) + rows * (bh + look.px(8)) + look.px(8)
        x0 = (look.w - w) // 2
        visible = view.visible_h()
        y0 = top + max(look.px(8), (visible - h) // 2 - look.px(NAV_H) // 2)
        body.create_image(x0, y0, image=look.alert_box(w, h), anchor="nw")
        app.clear_windows(view, (x0, y0, x0 + w, y0 + h))
        y = y0 + look.px(20)
        cx = x0 + w / 2
        for text, font, height in ((alert.title, title_font, th), (alert.message, msg_font, mh)):
            if not text:
                continue
            body.create_text(cx, y - 1, text=text, font=font, fill="#000000", width=inner, justify="center",
                             anchor="n")
            body.create_text(cx, y, text=text, font=font, fill="#ffffff", width=inner, justify="center", anchor="n")
            y += height + look.px(8)
        y += look.px(10)
        pad = look.px(12)
        if len(alert.buttons) <= 2:
            n = len(alert.buttons)
            bw = (w - 2 * pad - (n - 1) * look.px(8)) // n
            spots = [(x0 + pad + i * (bw + look.px(8)), y, bw) for i in range(n)]
        else:
            bw = w - 2 * pad
            spots = [(x0 + pad, y + i * (bh + look.px(8)), bw) for i in range(len(alert.buttons))]
        for i, (button, (bx, by, bw_)) in enumerate(zip(alert.buttons, spots)):
            key = ("alert", i)
            pressed = view.pressed == key
            body.create_image(bx, by, image=look.alert_button(bw_, button.preferred, pressed), anchor="nw")
            font = look.font(18, True)
            body.create_text(bx + bw_ / 2, by + bh / 2 - 1, text=button.label, font=font, fill="#000000")
            body.create_text(bx + bw_ / 2, by + bh / 2, text=button.label, font=font, fill="#ffffff")
            view.hits.append(("body", _Hit(key, (bx, by, bx + bw_, by + bh),
                                           functools.partial(app.press_alert, view, button))))


THEME = Theme()


class App:
    """the window: a navigation stack of screens, alerts and the spinner clock."""

    def __init__(self, title: str, class_name: str = "fourscore", theme: Theme = THEME) -> None:
        import tkinter as tk
        self.tk = tk
        # for a first screen that names none
        self.theme = theme
        self._looks: dict[type[Look], Look] = {}
        self.root = tk.Tk(className=class_name)
        self.root.title(title)
        self.scale = pick_scale(self.root.winfo_screenheight())
        self.look = look = self.look_for(theme)
        self.height = look.h
        self.root.geometry(f"{look.w}x{look.h}")
        self.root.resizable(False, False)
        self.root.configure(background="#000000")
        bar_h = look.px(NAV_H)
        self.bar = tk.Canvas(self.root, width=look.w, height=bar_h, highlightthickness=0, borderwidth=0,
                             background="#000000")
        self.body = tk.Canvas(self.root, width=look.w, height=look.h - bar_h, highlightthickness=0, borderwidth=0,
                              background=COLORS["cell"])
        self.bar.place(x=0, y=0)
        self.body.place(x=0, y=bar_h)
        self.stack: list[Screen] = []
        # images tk would otherwise drop, such as the window icon
        self.keep: list[Any] = []
        self.views: dict[int, _View] = {}
        self._tags = 0
        self.animating = False
        self.spin_frame = 0
        for canvas, where in ((self.bar, "bar"), (self.body, "body")):
            canvas.bind("<ButtonPress-1>", functools.partial(self._event, "press", where))
            canvas.bind("<B1-Motion>", functools.partial(self._event, "motion", where))
            canvas.bind("<ButtonRelease-1>", functools.partial(self._event, "release", where))
            canvas.bind("<Motion>", functools.partial(self._hover, where))
            canvas.bind("<Button-4>", functools.partial(self._wheel, -3))
            canvas.bind("<Button-5>", functools.partial(self._wheel, 3))
            canvas.bind("<MouseWheel>", lambda e: self._wheel(-3 if e.delta > 0 else 3))
        self.root.bind("<Return>", lambda e: self._on_return())
        self.root.bind("<KP_Enter>", lambda e: self._on_return())
        self.root.bind("<Escape>", lambda e: self._on_escape())
        self.root.bind("<Left>", lambda e: self._on_arrow(-1))
        self.root.bind("<Right>", lambda e: self._on_arrow(1))
        self.root.after(SPIN_MS, self._spin)

    def look_for(self, theme: Theme) -> Look:
        """the theme's fonts and images, which are made once for the window."""
        look = self._looks.get(theme.look)
        if look is None:
            look = self._looks[theme.look] = theme.look(self.root, self.scale)
        return look

    def _set_height(self, height: int) -> None:
        if height != self.height:
            self.height = height
            self.body.configure(height=height - self.look.px(NAV_H))
            self.root.geometry(f"{self.look.w}x{height}")

    # input goes to the top screen, and nowhere while a slide runs

    def _event(self, kind: str, where: str, e: Any) -> None:
        if self.animating or self.top is None:
            return
        view = self._view(self.top)
        if kind == "press":
            view.on_press(where, e)
        elif kind == "motion":
            view.on_motion(where, e)
        else:
            view.on_release(where, e)

    def _hover(self, where: str, e: Any) -> None:
        if self.animating or self.top is None or self.alert_open():
            return
        view = self._view(self.top)
        y = e.y + (self.look.px(NAV_H) + view.scroll if where == "body" else 0)
        self.top.on_hover(e.x / self.scale, y / self.scale)

    def _wheel(self, units: int, e: Any = None) -> None:
        if not self.animating and self.top is not None:
            self._view(self.top).scroll_by(units)

    # the stack

    @property
    def top(self) -> Screen | None:
        return self.stack[-1] if self.stack else None

    def _view(self, screen: Screen) -> _View:
        view = self.views.get(id(screen))
        if view is None:
            self._tags += 1
            view = _View(self, screen, f"screen{self._tags}")
            self.views[id(screen)] = view
        return view

    def _adopt(self, screen: Screen, before: Screen | None) -> None:
        screen.app = self
        if screen.theme is None:
            screen.theme = before.theme if before is not None else self.theme

    def push(self, screen: Screen, animate: bool = True) -> None:
        before = self.top
        self._adopt(screen, before)
        self.stack.append(screen)
        self._transition(before, screen, forward=True, animate=animate and before is not None)

    def pop(self) -> None:
        if len(self.stack) < 2 or self.animating:
            return
        leaving = self.stack.pop()
        self._transition(leaving, self.stack[-1], forward=False, animate=True, drop=leaving)

    def pop_to(self, screen: Screen) -> None:
        if screen not in self.stack or self.top is screen:
            return
        leaving = self.stack[-1]
        while self.stack[-1] is not screen:
            dropped = self.stack.pop()
            if dropped is not leaving:
                self._forget(dropped)
        self._transition(leaving, screen, forward=False, animate=True, drop=leaving)

    def replace(self, screens: list[Screen], animate: bool = True) -> None:
        """swaps the whole stack, sliding forward to its last screen."""
        before = self.top
        old = list(self.stack)
        for s in screens:
            self._adopt(s, before)
        self.stack = list(screens)
        for s in old:
            if s is not before and s not in screens:
                self._forget(s)
        drop = before if before is not None and before not in screens else None
        self._transition(before, screens[-1], forward=True, animate=animate and before is not None, drop=drop)

    def _hide(self, view: _View) -> None:
        """takes a covered screen off the canvases; its widgets live on for when it shows again."""
        view.visible = False
        self.bar.delete(view.tag)
        self.body.delete(view.tag)
        view.windows.clear()

    def _forget(self, screen: Screen) -> None:
        view = self.views.pop(id(screen), None)
        if view is not None:
            self._hide(view)
            for widget in list(view.entries.values()) + list(view.widgets.values()):
                widget.destroy()

    def _shift(self, view: _View, x: float) -> None:
        dx = round(x) - round(view.dx)
        if dx:
            self.bar.move(view.tag, dx, 0)
            self.body.move(view.tag, dx, 0)
        view.dx = x

    def _transition(self, old: Screen | None, new: Screen, forward: bool, animate: bool,
                    drop: Screen | None = None) -> None:
        w = self.look.w
        sign = 1 if forward else -1
        new_view = self._view(new)
        new_view.visible = True
        new_view.dx = sign * w if animate and old is not None else 0.0
        # both screens have to fit while they slide, so the window only shrinks once the taller one is gone
        self._set_height(max(new_view.look.h, self.height) if animate and old is not None else new_view.look.h)
        self.redraw(new)
        if not animate or old is None:
            if old is not None and old is not new:
                self._hide(self._view(old))
            if drop is not None:
                self._forget(drop)
            new.shown()
            return
        old_view = self._view(old)
        self.animating = True
        start = int(self.root.tk.call("clock", "milliseconds"))

        def step() -> None:
            t = min(1.0, (int(self.root.tk.call("clock", "milliseconds")) - start) / SLIDE_MS)
            # ease in and out, as the phone's navigation controller does
            ease = t * t * (3 - 2 * t)
            self._shift(new_view, sign * w * (1 - ease))
            self._shift(old_view, -sign * w * ease)
            if t < 1.0:
                self.root.update_idletasks()
                self.root.after(FRAME_MS, step)
                return
            self._hide(old_view)
            self._set_height(new_view.look.h)
            self.animating = False
            if drop is not None:
                self._forget(drop)
            new.shown()
        step()

    # drawing

    def _probe(self, canvas: Any) -> int:
        """the id the next item on canvas will get; tk numbers items in creation order."""
        item = canvas.create_line(0, 0, 0, 0)
        canvas.delete(item)
        return int(item)

    def redraw(self, screen: Screen | None = None) -> None:
        screen = screen or self.top
        if screen is None:
            return
        view = self._view(screen)
        if not view.visible:
            return
        look, theme, bar, body = view.look, view.theme, self.bar, self.body
        bar.delete(view.tag)
        for item in body.find_withtag(view.tag):
            if str(body.type(item)) != "window":
                body.delete(item)
        view.used = set()
        view.hits = []
        bar_mark, body_mark = self._probe(bar), self._probe(body)
        bar_h = look.px(NAV_H)
        if screen.has_bar:
            theme.draw_bar(self, view, screen)
        form = theme.form(self, view)
        if not screen.has_bar:
            # without a bar the content starts at the top of the window, under where the bar would be
            form.y = -NAV_H
        form.gap(theme.top_gap(screen.style))
        screen.content(form)
        view.content_h = max(look.px(form.y + 10), view.visible_h())
        bg_top = 0 if screen.has_bar else -bar_h
        background = look.background(screen.style, view.content_h - bg_top)
        bg = body.create_image(0, bg_top, image=background, anchor="nw")
        body.tag_lower(bg)
        if not screen.has_bar:
            bar.create_image(0, 0, image=background, anchor="nw")
            bar.tag_lower(bar.find_all()[-1])
            if screen.left_button() is not None:
                theme.bar_items(self, view, screen)
        view.shade = theme.bar_shadow(self, view, screen) if screen.has_bar else 0
        # a text field that moves bares the canvas's own color until the next paint, so that color is the
        # one the field sits on
        if screen is self.top:
            cell = theme.colors["cell"]
            body.configure(background=dimmed(cell) if view.alert is not None else cell)
        view.scroll = max(0, min(view.max_scroll(), view.scroll))
        if view.alert is not None:
            theme.draw_alert(self, view)
        for canvas, mark in ((bar, bar_mark), (body, body_mark)):
            for item in canvas.find_all():
                if item >= mark:
                    canvas.addtag_withtag(view.tag, item)
        # drawn at content positions; one move puts them where the slide and the scroll have them
        bar.move(view.tag, round(view.dx), 0)
        body.move(view.tag, round(view.dx), -view.scroll)
        if view.shade:
            # the bar's shadow stays under the bar while the page scrolls
            body.move(view.shade, 0, view.scroll)
        for key in [k for k in view.windows if k not in view.used]:
            body.delete(view.windows.pop(key))

    def clear_windows(self, view: _View, box: tuple[float, float, float, float]) -> None:
        """takes away the text fields an alert covers, since a canvas window always draws over it."""
        x0, y0, x1, y1 = box
        for name, item in list(view.windows.items()):
            fx0, fy0, fx1, fy1 = self.body.bbox(item)
            if fx0 < x1 and x0 < fx1 and fy0 < y1 and y0 < fy1:
                self.body.delete(view.windows.pop(name))

    def press_alert(self, view: _View, button: AlertButton) -> None:
        view.alert = None
        self.redraw(view.screen)
        if button.action is not None:
            button.action()

    def alert(self, title: str, message: str, buttons: list[AlertButton], screen: Screen | None = None) -> None:
        screen = screen or self.top
        if screen is None:
            return
        view = self._view(screen)
        view.alert = Alert(title, message, buttons or [AlertButton("OK", preferred=True)])
        self.redraw(screen)

    def alert_open(self, screen: Screen | None = None) -> bool:
        screen = screen or self.top
        return screen is not None and self._view(screen).alert is not None

    def spring_back(self, view: _View, dx: float) -> None:
        """slides a released slider knob home."""
        offset = [max(0.0, dx)]

        def step() -> None:
            offset[0] *= 0.6
            if offset[0] < 1:
                offset[0] = 0.0
            view.slider_offset = offset[0]
            self.redraw(view.screen)
            if offset[0] > 0:
                self.root.after(FRAME_MS, step)
        step()

    def _spin(self) -> None:
        self.spin_frame = (self.spin_frame + 1) % 12
        screen = self.top
        if screen is not None and not self.animating:
            view = self.views.get(id(screen))
            if view is not None:
                for item in self.body.find_withtag("spinner"):
                    spec = next(t for t in self.body.gettags(item) if t.startswith("spin:"))
                    _, size, color = spec.split(":")
                    self.body.itemconfigure(item, image=view.look.spinner(self.spin_frame, float(size), color))
                view.theme.tick(self, view)
        try:
            self.root.after(SPIN_MS, self._spin)
        except self.tk.TclError:
            pass

    # keys

    def _on_return(self) -> None:
        screen = self.top
        if screen is None or self.animating:
            return
        view = self._view(screen)
        if view.alert is not None:
            chosen = next((b for b in view.alert.buttons if b.preferred), view.alert.buttons[-1])
            view.alert = None
            self.redraw(screen)
            if chosen.action is not None:
                chosen.action()
            return
        screen.on_return()

    def _on_escape(self) -> None:
        screen = self.top
        if screen is None or self.animating:
            return
        view = self._view(screen)
        if view.alert is not None:
            chosen = next((b for b in view.alert.buttons if not b.preferred), None)
            view.alert = None
            self.redraw(screen)
            if chosen is not None and chosen.action is not None:
                chosen.action()
            return
        screen.on_escape()

    def _on_arrow(self, step: int) -> None:
        if self.top is not None and not self.animating and not self.alert_open():
            self.top.on_arrow(step)

    def run(self) -> None:
        self.root.mainloop()

    def close(self) -> None:
        try:
            self.root.destroy()
        except self.tk.TclError:
            pass
