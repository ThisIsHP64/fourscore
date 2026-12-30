"""the ios 7 look of the launcher windows, for the iphone 5.

it draws the same screens as ios5.py, from the same Form calls, so nothing here holds a
string or decides what a button does. colors and sizes were measured on pictures of the
emulated phone's own Settings and Setup screens.
"""
from __future__ import annotations

import functools
import time
from typing import Any, Callable, Sequence

from .ios5 import (NAV_H, ROW_H, SCREEN_W, SETTINGS, SETUP, App, Cell, Form, Look, Raster, Screen, Theme, _Hit, _View,
                   hex_color, hex_rgb, mix, paint_rrect, paint_strokes)

BLUE = "#007aff"
GREEN = "#4cd964"
COLORS = {
    "cell": "#ffffff",
    "separator": "#c8c7cc",
    "label": "#000000",
    "value": "#8e8e93",
    "disabled": "#b4b4b9",
    "subtitle": "#8e8e93",
    "ok": "#2e9e45",
    "bad": "#ff3b30",
    "chevron": "#c7c7cc",
    "page": "#efeff4",
    "setup": "#ffffff",
    "header": "#6d6d72",
    "bar": "#f7f7f7",
    "bar_line": "#b2b2b2",
    "select": "#d9d9d9",
}
LOG_COLORS = {"background": "#f7f7f7", "foreground": "#3a3a3c", "scrollbar": "#c7c7cc"}

# the left edge of text and of the lines between cells, in points
INSET = 15
# the space between two tables, and between a table and a small text next to it
GROUP_GAP, TEXT_GAP = 35, 8
SWITCH_W, SWITCH_H = 51, 31
ALERT_W = 270
# how far the first screen has to be dragged, as a part of its width
SLIDE_DONE = 0.35
SHIMMER_S = 2.2
SHIMMER_DARK, SHIMMER_LIGHT = hex_rgb("#a6a6a6"), hex_rgb("#e6e6e6")
# thin faces for the large word, best first; the fallback is the regular face
LIGHT_FAMILIES = ("Helvetica Neue UltraLight", "Helvetica Neue Light", "Lato Light", "Ubuntu Light", "Roboto Light",
                  "Open Sans Light", "DejaVu Sans Light")


class Look7(Look):
    screen_h = 568

    def __init__(self, root: Any, scale: float) -> None:
        super().__init__(root, scale)
        self._light_fonts: dict[float, Any] = {}

    def line(self) -> int:
        """the width of a hairline in pixels."""
        return max(1, round(self.scale * 0.5))

    def light(self, size: float) -> Any:
        """a thin face; tk only finds one by its full name, and silently gives another family if it is missing."""
        if size not in self._light_fonts:
            for name in LIGHT_FAMILIES:
                font = self._tkfont.Font(root=self.root, family=name, size=-self.px(size))
                if name.startswith(font.actual("family")):
                    break
            else:
                font = self.font(size)
            self._light_fonts[size] = font
        return self._light_fonts[size]

    def background(self, style: str, height: int) -> Any:
        height = -(-max(height, self.h) // 256) * 256
        color = COLORS["page"] if style == SETTINGS else COLORS["setup"]
        return self._photo_tiled(("flat", style, height), self.w, height, [[color]])

    def switch(self, on: bool, enabled: bool) -> Any:
        w, h, pad = self.px(SWITCH_W), self.px(SWITCH_H), self.px(3)

        def make() -> Raster:
            # room below and around for the knob's shadow
            r = Raster(w + 2 * pad, h + 2 * pad)
            box = (pad, pad, pad + w, pad + h)
            b = max(1.0, 1.5 * self.scale)
            if on:
                paint_rrect(r, box, h / 2, GREEN if enabled else "#a5ecb1")
            else:
                paint_rrect(r, box, h / 2, "#e5e5e5")
                paint_rrect(r, (box[0] + b, box[1] + b, box[2] - b, box[3] - b), h / 2 - b, "#ffffff")
            d = h - 2 * b
            x = box[2] - b - d if on else box[0] + b
            y = box[1] + b
            for grow, dy, alpha in ((2.0, 2.0, 0.05), (1.0, 2.0, 0.08), (0.4, 1.0, 0.12)):
                g, s = grow * self.scale, dy * self.scale
                paint_rrect(r, (x - g, y - g + s, x + d + g, y + d + g + s), d / 2 + g, "#000000", alpha)
            paint_rrect(r, (x, y, x + d, y + d), d / 2, "#ffffff")
            return r
        return self._photo_png(("switch7", on, enabled, w), make)

    def chevron(self, color: str) -> Any:
        w, h = self.px(9), self.px(14)

        def make() -> Raster:
            r = Raster(w, h)
            s = self.scale
            paint_strokes(r, [(1.5 * s, 1.5 * s, 7 * s, 7 * s), (7 * s, 7 * s, 1.5 * s, 12.5 * s)], 2 * s, color)
            return r
        return self._photo_png(("chevron7", color, w), make)

    def tick(self, color: str) -> Any:
        w, h = self.px(15), self.px(13)

        def make() -> Raster:
            r = Raster(w, h)
            s = self.scale
            paint_strokes(r, [(1.5 * s, 7 * s, 5 * s, 10.7 * s), (5 * s, 10.7 * s, 13.2 * s, 1.8 * s)], 1.8 * s, color)
            return r
        return self._photo_png(("tick7", color, w), make)

    def back_arrow(self, color: str) -> Any:
        w, h = self.px(13), self.px(22)

        def make() -> Raster:
            r = Raster(w, h)
            s = self.scale
            paint_strokes(r, [(11 * s, 2 * s, 2.2 * s, 11 * s), (2.2 * s, 11 * s, 11 * s, 20 * s)], 2.6 * s, color)
            return r
        return self._photo_png(("back7", color, w), make)

    def slide_arrow(self, color: str) -> Any:
        w, h = self.px(12), self.px(26)

        def make() -> Raster:
            r = Raster(w, h)
            s = self.scale
            paint_strokes(r, [(1.5 * s, 2 * s, 10 * s, 13 * s), (10 * s, 13 * s, 1.5 * s, 24 * s)], 1.8 * s, color)
            return r
        return self._photo_png(("slide7", color, w), make)

    def pill(self, w: int, h: int) -> Any:
        """the blue behind the name of the highlighted phone."""
        def make() -> Raster:
            r = Raster(w, h)
            paint_rrect(r, (0, 0, w, h), self.px(5), BLUE)
            return r
        return self._photo_png(("pill7", w, h), make)

    def progress(self, w: int, fraction: float) -> Any:
        h = max(2, self.px(2.5))
        filled = round(max(0.0, min(1.0, fraction)) * w)

        def make() -> Raster:
            r = Raster(w, h)
            paint_rrect(r, (0, 0, w, h), h / 2, "#c9c9ce")
            if filled >= h:
                paint_rrect(r, (0, 0, filled, h), h / 2, BLUE)
            return r
        return self._photo_png(("progress7", w, filled), make)

    def alert_box(self, w: int, h: int) -> Any:
        def make() -> Raster:
            r = Raster(w, h)
            paint_rrect(r, (0, 0, w, h), self.px(7), "#f8f8f8")
            return r
        return self._photo_png(("alert7", w, h), make)

    def alert_press(self, w: int, h: int, left: bool, right: bool) -> Any:
        """the grey of a pressed alert button, round where the box is."""
        def make() -> Raster:
            r = Raster(w, h)
            rad = self.px(7)
            paint_rrect(r, (0, 0, w, h), (0, 0, rad if right else 0, rad if left else 0), "#e2e2e4")
            return r
        return self._photo_png(("alertpress7", w, h, left, right), make)

    def set_up_phone(self) -> Any:
        """a phone in outline with four ticked rows, for the Thank You screen."""
        w, h = self.px(104), self.px(210)

        def make() -> Raster:
            r = Raster(w, h)
            s = self.scale
            line = 1.5 * s
            grey, white = "#8e8e93", "#ffffff"
            paint_rrect(r, (0, 0, w, h), 16 * s, grey)
            paint_rrect(r, (line, line, w - line, h - line), 16 * s - line, white)
            top, bottom = 28 * s, h - 34 * s
            paint_rrect(r, (8 * s, top, w - 8 * s, bottom), 0, grey)
            paint_rrect(r, (8 * s + line, top + line, w - 8 * s - line, bottom - line), 0, white)
            cx = w / 2
            paint_rrect(r, (cx - 9 * s, 13 * s, cx + 9 * s, 15.5 * s), 1.2 * s, grey)
            for rad, color in ((10 * s, grey), (10 * s - line, white)):
                paint_rrect(r, (cx - rad, h - 17 * s - rad, cx + rad, h - 17 * s + rad), rad, color)
            for i in range(4):
                x, y = 24 * s, top + (24 + i * 33) * s
                paint_rrect(r, (x - 8 * s, y - 8 * s, x + 8 * s, y + 8 * s), 8 * s, BLUE)
                paint_strokes(r, [(x - 3.8 * s, y + 0.4 * s, x - 1.2 * s, y + 3.2 * s),
                                  (x - 1.2 * s, y + 3.2 * s, x + 4 * s, y - 3.2 * s)], 1.5 * s, white)
                paint_rrect(r, (x + 14 * s, y - 4.5 * s, w - 18 * s, y - 1.5 * s), 1.5 * s, "#c7c7cc")
                paint_rrect(r, (x + 14 * s, y + 2 * s, w - 34 * s, y + 5 * s), 1.5 * s, "#e0e0e4")
            return r
        return self._photo_png(("set-up-phone7", w, h), make)


class Form7(Form):
    """the same calls, laid out as full width tables with small grey texts between them."""

    look: Look7

    def __init__(self, app: App, view: _View) -> None:
        super().__init__(app, view)
        # what was drawn last, since the space above a table depends on it
        self._last = ""

    def _note(self, text: str, size: float, color: str) -> None:
        item = self.text(self._px(INSET), self._px(self.y), text, self.look.font(size), color,
                         width=self._px(SCREEN_W - 2 * INSET))
        self.y = self._bottom(item)

    def paragraph(self, text: str, size: float = 16, bold: bool = False, color: str = "") -> None:
        fill = color or (self.colors["label"] if self.style == SETUP else self.colors["header"])
        item = self.text(self._px(SCREEN_W / 2), self._px(self.y), text, self.look.font(size, bold), fill, "n",
                         width=self._px(SCREEN_W - 40), justify="center")
        self.y = self._bottom(item) + 4
        self._last = "text"

    def header(self, text: str) -> None:
        if self._last:
            self.y += 22
        # ios 7 shows these in capitals, whatever the string says
        self._note(text.upper(), 13.5, self.colors["header"])
        self.y += TEXT_GAP
        self._last = "header"

    def footer(self, text: str, color: str = "") -> None:
        if self._last == "group":
            self.y += TEXT_GAP
        self._note(text, 13.5, color or self.colors["header"])
        self.y += 4
        self._last = "footer"

    def link(self, text: str, action: Callable[[], None] | str) -> None:
        go = self.opener(action)
        key = self._key("link")
        self.y += 14
        fill = "#99caff" if self.view.pressed == key else BLUE
        item = self.text(self._px(SCREEN_W / 2), self._px(self.y), text, self.look.font(16), fill, "n")
        x0, y0, x1, y1 = self.c.bbox(item)
        self.view.hits.append(("body", _Hit(key, (x0 - 8, y0 - 8, x1 + 8, y1 + 8), go)))
        self.y = self._bottom(item) + 10
        self._last = "text"

    def group(self, cells: Sequence[Cell]) -> None:
        if not cells:
            return
        look, c = self.look, self.c
        if self._last == "group":
            self.y += GROUP_GAP
        elif self._last == "footer":
            self.y += 18
        line = look.line()
        x1 = self._px(SCREEN_W)
        y = top = self._px(self.y)
        for i, cell in enumerate(cells):
            height = cell.height or (ROW_H + (16 if cell.subtitle else 0) + (10 if cell.progress is not None else 0))
            bottom = y + self._px(height)
            c.create_rectangle(0, y, x1, bottom, fill=self.colors["cell"], width=0)
            self._cell(cell, 0, y, x1, bottom, i == 0, i == len(cells) - 1)
            if i:
                self._line(self._px(INSET), y, x1, line)
            y = bottom
        self._line(0, top, x1, line)
        self._line(0, y - line, x1, line)
        self.y = y / look.scale
        self._last = "group"

    def _line(self, x0: int, y: int, x1: int, width: int) -> None:
        self.c.create_rectangle(x0, y, x1, y + width, fill=self.colors["separator"], width=0)

    def _cell(self, cell: Cell, x0: int, y0: int, x1: int, y1: int, first: bool, last: bool) -> None:
        look, c, view, colors = self.look, self.c, self.view, self.colors
        key = self._key("cell")
        tappable = cell.enabled and cell.action is not None and cell.accessory != "switch" and cell.entry is None
        if tappable and view.pressed == key:
            c.create_rectangle(x0, y0, x1, y1, fill=colors["select"], width=0)
        pad = self._px(INSET)
        right = x1 - pad
        mid = (y0 + y1) / 2
        if cell.accessory == "chevron":
            img = look.chevron(colors["chevron"])
            c.create_image(right, mid, image=img, anchor="e")
            right -= img.width() + self._px(10)
        elif cell.accessory == "check" and cell.on:
            img = look.tick(BLUE)
            c.create_image(right, mid, image=img, anchor="e")
            right -= img.width() + self._px(10)
        elif cell.accessory == "spinner":
            img = look.spinner(self.app.spin_frame, 20, "#8e8e93")
            c.create_image(right, mid, image=img, anchor="e", tags=("spinner", "spin:20:#8e8e93"))
            right -= img.width() + self._px(8)
        elif cell.accessory == "switch":
            right = self._switch(cell, right, mid) - self._px(8)
        font = look.font(17)
        if cell.destructive:
            label_color = colors["bad"]
        elif not cell.enabled:
            label_color = colors["disabled"]
        else:
            # a row that is itself a button is blue, as the phone's are
            label_color = BLUE if cell.centered else colors["label"]
        two_lines = bool(cell.subtitle) or cell.progress is not None
        text_y, anchor = (y0 + self._px(10), "nw") if two_lines else (mid, "w")
        if cell.centered:
            c.create_text((x0 + x1) / 2, mid, text=look.fit(cell.label, font, x1 - x0 - 2 * pad), font=font,
                          fill=label_color, anchor="center")
        elif cell.entry is not None:
            left = x0 + pad
            if cell.label:
                c.create_text(left, mid, text=cell.label, font=font, fill=label_color, anchor="w")
                left += font.measure(cell.label) + self._px(12)
            self._entry(cell.entry, left, mid, right)
        else:
            value_w = 0
            if cell.value:
                value = look.fit(cell.value, font, (right - x0) // 2)
                value_w = font.measure(value) + self._px(8)
                c.create_text(right, text_y, text=value, font=font, fill=colors["value"],
                              anchor="ne" if two_lines else "e")
            label = look.fit(cell.label, font, right - value_w - x0 - pad, keep_end=cell.subtitle != "")
            c.create_text(x0 + pad, text_y, text=label, font=font, fill=label_color, anchor=anchor)
            if cell.subtitle:
                small = look.font(12.5)
                c.create_text(x0 + pad, text_y + self._px(23), text=look.fit(cell.subtitle, small, right - x0 - pad),
                              font=small, fill=cell.subtitle_color or colors["subtitle"], anchor="nw")
            if cell.progress is not None:
                c.create_image(x0 + pad, y1 - self._px(11), image=look.progress(right - x0 - pad, cell.progress),
                               anchor="nw")
        if tappable:
            view.hits.append(("body", _Hit(key, (x0, y0, x1, y1), cell.action)))

    def _switch(self, cell: Cell, right: int, mid: float) -> int:
        img = self.look.switch(cell.on, cell.enabled)
        pad = self._px(3)
        left: int = right - self._px(SWITCH_W)
        self.c.create_image(left - pad, mid, image=img, anchor="w")
        if cell.enabled and cell.action is not None:
            half = self._px(SWITCH_H) / 2 + 6
            self.view.hits.append(("body", _Hit(self._key("switch"), (left - 4, mid - half, right + 4, mid + half),
                                                cell.action)))
        return left

    def button(self, label: str, action: Callable[[], None], enabled: bool = True) -> None:
        """a large blue word; ios 7 gives its buttons no edge."""
        key = self._key("button")
        fill = self.colors["disabled"] if not enabled else "#99caff" if self.view.pressed == key else BLUE
        top = self._px(self.y + 10)
        height = self._px(44)
        self.c.create_text(self._px(SCREEN_W / 2), top + height / 2, text=label, font=self.look.font(21), fill=fill)
        if enabled:
            self.view.hits.append(("body", _Hit(key, (self._px(20), top, self._px(SCREEN_W - 20), top + height),
                                                action)))
        self.y += 58
        self._last = "text"

    def spinner(self) -> None:
        look, color = self.look, "#8e8e93"
        self.c.create_image(look.px(SCREEN_W / 2), look.px(self.y), anchor="n",
                            image=look.spinner(self.app.spin_frame, 37, color),
                            tags=("spinner", f"spin:37:{color}"))
        self.y += 37 + 12
        self._last = "text"

    def progress(self, fraction: float, width: float = SCREEN_W - 40) -> None:
        self.y += 4
        super().progress(fraction, width)

    def image(self, img: Any) -> None:
        super().image(img)
        self._last = "text"

    def widget(self, key: str, make: Callable[[Any], Any], height: float) -> Any:
        if self._last == "group":
            self.y += 12
        self._last = "text"
        return super().widget(key, make, height)

    def welcome(self, title: str, text: str, label: str, done: Callable[[], None]) -> None:
        """a thin word on white. the whole page follows the finger, and moves on once it is far enough."""
        look, c, view = self.look, self.c, self.view
        travel = look.w * SLIDE_DONE
        offset = max(0.0, view.slider_offset)
        cx = look.w / 2 + offset
        size = 66.0
        font = look.light(size)
        while font.measure(title) > self._px(SCREEN_W - 40) and size > 30:
            size -= 2
            font = look.light(size)
        # placed as on the phone, whose word has its middle at 258 of 568 points
        c.create_text(cx, self._px(258 - NAV_H), text=title, font=font, fill="#000000")
        c.create_text(cx, self._px(320 - NAV_H), text=text, font=look.font(18), fill="#000000")
        small = look.font(23)
        y = self._px(510 - NAV_H)
        arrow = look.slide_arrow("#b4b4b4")
        x = cx - (arrow.width() + self._px(11) + small.measure(label)) / 2
        c.create_image(x, y, image=arrow, anchor="w")
        x += arrow.width() + self._px(11)
        for i, letter in enumerate(label):
            c.create_text(x + small.measure(label[:i]), y, text=letter, font=small, anchor="w",
                          fill=shimmer(i, len(label)), tags=("shimmer", f"shim:{i}:{len(label)}"))

        def drag(dx: float, released: bool) -> None:
            if not released:
                view.slider_offset = max(0.0, dx)
                self.app.redraw(view.screen)
            elif dx >= travel:
                view.slider_offset = 0.0
                done()
            else:
                self.app.spring_back(view, dx)
        view.hits.append(("body", _Hit(("slider",), (0, -self._px(NAV_H), look.w, look.h), None, drag)))
        self.y = look.screen_h - NAV_H - 10


def shimmer(index: int, count: int, now: float | None = None) -> str:
    """the grey of one letter of the slide text; a light band runs over it from the left."""
    t = ((time.monotonic() if now is None else now) / SHIMMER_S) % 1.0
    band = t * (count + 12) - 6
    return hex_color(mix(SHIMMER_DARK, SHIMMER_LIGHT, max(0.0, 1 - abs(index - band) / 4)))


class Theme7(Theme):
    colors = COLORS
    log_colors = LOG_COLORS
    look = Look7
    form = Form7

    def top_gap(self, style: str) -> float:
        return 22 if style == SETTINGS else 14

    def draw_bar(self, app: App, view: _View, screen: Screen) -> None:
        look = view.look
        assert isinstance(look, Look7)
        h, line = look.px(NAV_H), look.line()
        setup = screen.style == SETUP
        app.bar.create_rectangle(0, 0, look.w, h, fill=COLORS["setup"] if setup else COLORS["bar"], width=0)
        if not setup:
            app.bar.create_rectangle(0, h - line, look.w, h, fill=COLORS["bar_line"], width=0)
        self.bar_items(app, view, screen)

    def bar_shadow(self, app: App, view: _View, screen: Screen) -> int:
        return 0

    def bar_items(self, app: App, view: _View, screen: Screen) -> None:
        look, bar = view.look, app.bar
        assert isinstance(look, Look7)
        mid = look.px(NAV_H) / 2
        reserve = 0
        for button, side in ((screen.left_button(), "left"), (screen.right_button(), "right")):
            if button is None:
                continue
            font = look.font(17, button.kind == "done")
            key = ("bar", side)
            color = COLORS["disabled"] if not button.enabled else "#99caff" if view.pressed == key else BLUE
            w = font.measure(button.label)
            if side == "left":
                x = look.px(8)
                if button.kind == "back":
                    arrow = look.back_arrow(color)
                    bar.create_image(x, mid, image=arrow, anchor="w")
                    x += arrow.width() + look.px(5)
                bar.create_text(x, mid, text=button.label, font=font, fill=color, anchor="w")
                box = (0, 0, x + w + look.px(8), look.px(NAV_H))
                reserve = max(reserve, x + w)
            else:
                x = look.w - look.px(10) - w
                bar.create_text(x, mid, text=button.label, font=font, fill=color, anchor="w")
                box = (x - look.px(10), 0, look.w, look.px(NAV_H))
                reserve = max(reserve, look.w - x)
            if button.enabled:
                view.hits.append(("bar", _Hit(key, box, button.action)))
        font = look.font(17, True)
        bar.create_text(look.w / 2, mid, font=font, fill="#000000",
                        text=look.fit(screen.title, font, look.w - 2 * reserve - look.px(12)))

    def tick(self, app: App, view: _View) -> None:
        for item in app.body.find_withtag("shimmer"):
            spec = next(t for t in app.body.gettags(item) if t.startswith("shim:"))
            _, index, count = spec.split(":")
            app.body.itemconfigure(item, fill=shimmer(int(index), int(count)))

    def draw_alert(self, app: App, view: _View) -> None:
        look, body = view.look, app.body
        assert isinstance(look, Look7)
        alert = view.alert
        assert alert is not None
        top = view.scroll
        app.bar.create_image(0, 0, image=look.dim(), anchor="nw")
        body.create_image(0, top, image=look.dim(), anchor="nw")
        w, line = look.px(ALERT_W), look.line()
        inner = w - look.px(32)
        texts = [(text, font) for text, font in ((alert.title, look.font(17, True)), (alert.message, look.font(14)))
                 if text]
        # measured with throwaway items, since the box must be drawn before its text
        heights = []
        for text, font in texts:
            probe = body.create_text(0, 0, text=text, font=font, width=inner, anchor="nw")
            heights.append(body.bbox(probe)[3])
            body.delete(probe)
        side_by_side = len(alert.buttons) <= 2
        bh = look.px(44)
        text_h = look.px(19) + sum(heights) + look.px(4) * (len(texts) - 1) + look.px(19)
        h = text_h + bh * (1 if side_by_side else len(alert.buttons))
        x0 = (look.w - w) // 2
        y0 = top + max(look.px(8), (view.visible_h() - h) // 2 - look.px(NAV_H) // 2)
        body.create_image(x0, y0, image=look.alert_box(w, h), anchor="nw")
        app.clear_windows(view, (x0, y0, x0 + w, y0 + h))
        y = y0 + look.px(19)
        for (text, font), height in zip(texts, heights):
            body.create_text(x0 + w / 2, y, text=text, font=font, fill="#000000", width=inner, justify="center",
                             anchor="n")
            y += height + look.px(4)
        n = len(alert.buttons)
        for i, button in enumerate(alert.buttons):
            if side_by_side:
                bx0, bx1, by = x0 + w * i // n, x0 + w * (i + 1) // n, y0 + text_h
            else:
                bx0, bx1, by = x0, x0 + w, y0 + text_h + i * bh
            last_row = side_by_side or i == n - 1
            key = ("alert", i)
            if view.pressed == key:
                body.create_image(bx0, by, anchor="nw",
                                  image=look.alert_press(bx1 - bx0, bh, last_row and bx0 == x0,
                                                         last_row and bx1 == x0 + w))
            body.create_rectangle(bx0, by, bx1, by + line, fill=COLORS["separator"], width=0)
            if side_by_side and i:
                body.create_rectangle(bx0, by, bx0 + line, by + bh, fill=COLORS["separator"], width=0)
            body.create_text((bx0 + bx1) / 2, by + bh / 2, text=button.label, font=look.font(17, button.preferred),
                             fill=BLUE)
            view.hits.append(("body", _Hit(key, (bx0, by, bx1, by + bh),
                                           functools.partial(app.press_alert, view, button))))


THEME = Theme7()
