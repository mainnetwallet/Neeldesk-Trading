"""Pure-Python PNG candlestick chart renderer — zero C or system libraries.

Spec section 3.1: *"Chart images for the agents are rendered by a pure-Python
library with no system packages."*  This module honours that literally.  Its only
imports from the standard library are :mod:`zlib`, :mod:`struct` and
:mod:`binascii`; there is no Pillow, no Cairo, no matplotlib, no numpy, and no
subprocess.  The result is a valid 8-bit RGB PNG produced by our own rasteriser
and our own PNG encoder, which means the chart pipeline works identically on a
Windows VPS and a Linux box with nothing installed.

Components
----------

:class:`RasterImage`
    An RGB framebuffer in a :class:`bytearray` with pixel, rectangle, Bresenham
    line, dashed line, polyline and text primitives.  Coordinates are clipped, so
    no drawing call can corrupt memory or raise on out-of-range input.

:data:`FONT_5X7`
    A hand-defined 5x7 bitmap font covering ASCII 32..126, stored as integer
    constants (each row is 5 bits, most-significant bit leftmost).  Text is drawn
    by run-length filling of the set bits, which keeps a full chart well inside
    the latency budget.

:func:`encode_png`
    IHDR / IDAT / IEND with 8-bit RGB colour type 2, filter type 0 on every
    scanline, and correct CRC32 on every chunk.

:func:`render_chart`
    The chart itself: dark-theme candles with wicks, EMA20/EMA50/VWAP polylines,
    Bollinger bands, a shaded entry zone, a dashed red stop, green take-profit
    lines, entry/exit markers, a volume sub-panel, price gridlines with labels,
    time labels and a title/legend block.

Determinism
-----------

The output is a pure function of the arguments.  There is no clock read (``as_of``
defaults to the last bar's timestamp), no random jitter, no dictionary-order
dependence and no compression nondeterminism beyond a fixed :mod:`zlib` level.
Rendering the same bars twice produces byte-identical PNGs, which is what makes
the chart safe to hash, cache and diff.
"""

from __future__ import annotations

import binascii
import struct
import zlib
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from neeldesk.data.indicators import Bar, bollinger, ema, vwap
from neeldesk.money import ZERO, to_decimal

__all__ = [
    "FONT_5X7",
    "ChartMarker",
    "ChartOverlays",
    "ChartPlan",
    "ChartTarget",
    "RasterImage",
    "PALETTE",
    "encode_png",
    "render_chart",
    "render_chart_data_url",
    "render_to_file",
]

Color = tuple[int, int, int]

#: Dark trading-terminal palette.  Kept as a module constant so the frontend and
#: the PNG share one visual language.
PALETTE: dict[str, Color] = {
    "background": (11, 15, 20),
    "panel": (17, 24, 32),
    "panel_border": (32, 45, 58),
    "grid": (26, 36, 47),
    "axis_text": (139, 155, 172),
    "title": (226, 234, 242),
    "subtitle": (139, 155, 172),
    "bull": (38, 166, 154),
    "bear": (239, 83, 80),
    "bull_dim": (28, 110, 104),
    "bear_dim": (150, 52, 50),
    "wick": (168, 184, 200),
    "ema20": (79, 195, 247),
    "ema50": (255, 152, 0),
    "vwap": (224, 160, 48),
    "bb": (96, 125, 175),
    "bb_fill": (24, 38, 58),
    "entry_zone": (46, 125, 50),
    "stop": (239, 83, 80),
    "target": (102, 187, 106),
    "marker_entry": (79, 195, 247),
    "marker_exit": (255, 213, 79),
    "marker_stop": (239, 83, 80),
    "marker_target": (102, 187, 106),
    "volume_up": (38, 166, 154),
    "volume_down": (239, 83, 80),
    "no_data": (239, 83, 80),
    "regime_trend_up": (38, 166, 154),
    "regime_trend_down": (239, 83, 80),
    "regime_range": (255, 183, 77),
    "regime_squeeze": (126, 87, 194),
    "regime_shock": (255, 82, 82),
}

# --------------------------------------------------------------------------
# 5x7 bitmap font, ASCII 32..126
# --------------------------------------------------------------------------
#
# Each glyph is seven rows top-to-bottom.  A row is a 5-bit integer whose
# most-significant bit is the leftmost pixel, so 0b10001 is "#...#".
# Written as binary literals because a hex table of 665 numbers is unreviewable.

FONT_5X7: dict[str, tuple[int, int, int, int, int, int, int]] = {
    " ": (0b00000, 0b00000, 0b00000, 0b00000, 0b00000, 0b00000, 0b00000),
    "!": (0b00100, 0b00100, 0b00100, 0b00100, 0b00100, 0b00000, 0b00100),
    '"': (0b01010, 0b01010, 0b00000, 0b00000, 0b00000, 0b00000, 0b00000),
    "#": (0b01010, 0b01010, 0b11111, 0b01010, 0b11111, 0b01010, 0b01010),
    "$": (0b00100, 0b01111, 0b10100, 0b01110, 0b00101, 0b11110, 0b00100),
    "%": (0b11001, 0b11001, 0b00010, 0b00100, 0b01000, 0b10011, 0b10011),
    "&": (0b01100, 0b10010, 0b10100, 0b01000, 0b10101, 0b10010, 0b01101),
    "'": (0b00100, 0b00100, 0b00000, 0b00000, 0b00000, 0b00000, 0b00000),
    "(": (0b00010, 0b00100, 0b01000, 0b01000, 0b01000, 0b00100, 0b00010),
    ")": (0b01000, 0b00100, 0b00010, 0b00010, 0b00010, 0b00100, 0b01000),
    "*": (0b00000, 0b00100, 0b10101, 0b01110, 0b10101, 0b00100, 0b00000),
    "+": (0b00000, 0b00100, 0b00100, 0b11111, 0b00100, 0b00100, 0b00000),
    ",": (0b00000, 0b00000, 0b00000, 0b00000, 0b00110, 0b00100, 0b01000),
    "-": (0b00000, 0b00000, 0b00000, 0b11111, 0b00000, 0b00000, 0b00000),
    ".": (0b00000, 0b00000, 0b00000, 0b00000, 0b00000, 0b00110, 0b00110),
    "/": (0b00001, 0b00001, 0b00010, 0b00100, 0b01000, 0b10000, 0b10000),
    "0": (0b01110, 0b10001, 0b10011, 0b10101, 0b11001, 0b10001, 0b01110),
    "1": (0b00100, 0b01100, 0b00100, 0b00100, 0b00100, 0b00100, 0b01110),
    "2": (0b01110, 0b10001, 0b00001, 0b00010, 0b00100, 0b01000, 0b11111),
    "3": (0b11111, 0b00010, 0b00100, 0b00010, 0b00001, 0b10001, 0b01110),
    "4": (0b00010, 0b00110, 0b01010, 0b10010, 0b11111, 0b00010, 0b00010),
    "5": (0b11111, 0b10000, 0b11110, 0b00001, 0b00001, 0b10001, 0b01110),
    "6": (0b00110, 0b01000, 0b10000, 0b11110, 0b10001, 0b10001, 0b01110),
    "7": (0b11111, 0b00001, 0b00010, 0b00100, 0b01000, 0b01000, 0b01000),
    "8": (0b01110, 0b10001, 0b10001, 0b01110, 0b10001, 0b10001, 0b01110),
    "9": (0b01110, 0b10001, 0b10001, 0b01111, 0b00001, 0b00010, 0b01100),
    ":": (0b00000, 0b00110, 0b00110, 0b00000, 0b00110, 0b00110, 0b00000),
    ";": (0b00000, 0b00110, 0b00110, 0b00000, 0b00110, 0b00100, 0b01000),
    "<": (0b00010, 0b00100, 0b01000, 0b10000, 0b01000, 0b00100, 0b00010),
    "=": (0b00000, 0b00000, 0b11111, 0b00000, 0b11111, 0b00000, 0b00000),
    ">": (0b01000, 0b00100, 0b00010, 0b00001, 0b00010, 0b00100, 0b01000),
    "?": (0b01110, 0b10001, 0b00001, 0b00010, 0b00100, 0b00000, 0b00100),
    "@": (0b01110, 0b10001, 0b10111, 0b10101, 0b10111, 0b10000, 0b01110),
    "A": (0b00100, 0b01010, 0b10001, 0b10001, 0b11111, 0b10001, 0b10001),
    "B": (0b11110, 0b10001, 0b10001, 0b11110, 0b10001, 0b10001, 0b11110),
    "C": (0b01110, 0b10001, 0b10000, 0b10000, 0b10000, 0b10001, 0b01110),
    "D": (0b11110, 0b10001, 0b10001, 0b10001, 0b10001, 0b10001, 0b11110),
    "E": (0b11111, 0b10000, 0b10000, 0b11110, 0b10000, 0b10000, 0b11111),
    "F": (0b11111, 0b10000, 0b10000, 0b11110, 0b10000, 0b10000, 0b10000),
    "G": (0b01110, 0b10001, 0b10000, 0b10111, 0b10001, 0b10001, 0b01111),
    "H": (0b10001, 0b10001, 0b10001, 0b11111, 0b10001, 0b10001, 0b10001),
    "I": (0b01110, 0b00100, 0b00100, 0b00100, 0b00100, 0b00100, 0b01110),
    "J": (0b00111, 0b00010, 0b00010, 0b00010, 0b00010, 0b10010, 0b01100),
    "K": (0b10001, 0b10010, 0b10100, 0b11000, 0b10100, 0b10010, 0b10001),
    "L": (0b10000, 0b10000, 0b10000, 0b10000, 0b10000, 0b10000, 0b11111),
    "M": (0b10001, 0b11011, 0b10101, 0b10101, 0b10001, 0b10001, 0b10001),
    "N": (0b10001, 0b10001, 0b11001, 0b10101, 0b10011, 0b10001, 0b10001),
    "O": (0b01110, 0b10001, 0b10001, 0b10001, 0b10001, 0b10001, 0b01110),
    "P": (0b11110, 0b10001, 0b10001, 0b11110, 0b10000, 0b10000, 0b10000),
    "Q": (0b01110, 0b10001, 0b10001, 0b10001, 0b10101, 0b10010, 0b01101),
    "R": (0b11110, 0b10001, 0b10001, 0b11110, 0b10100, 0b10010, 0b10001),
    "S": (0b01111, 0b10000, 0b10000, 0b01110, 0b00001, 0b00001, 0b11110),
    "T": (0b11111, 0b00100, 0b00100, 0b00100, 0b00100, 0b00100, 0b00100),
    "U": (0b10001, 0b10001, 0b10001, 0b10001, 0b10001, 0b10001, 0b01110),
    "V": (0b10001, 0b10001, 0b10001, 0b10001, 0b10001, 0b01010, 0b00100),
    "W": (0b10001, 0b10001, 0b10001, 0b10101, 0b10101, 0b11011, 0b10001),
    "X": (0b10001, 0b10001, 0b01010, 0b00100, 0b01010, 0b10001, 0b10001),
    "Y": (0b10001, 0b10001, 0b01010, 0b00100, 0b00100, 0b00100, 0b00100),
    "Z": (0b11111, 0b00001, 0b00010, 0b00100, 0b01000, 0b10000, 0b11111),
    "[": (0b01110, 0b01000, 0b01000, 0b01000, 0b01000, 0b01000, 0b01110),
    "\\": (0b10000, 0b10000, 0b01000, 0b00100, 0b00010, 0b00001, 0b00001),
    "]": (0b01110, 0b00010, 0b00010, 0b00010, 0b00010, 0b00010, 0b01110),
    "^": (0b00100, 0b01010, 0b10001, 0b00000, 0b00000, 0b00000, 0b00000),
    "_": (0b00000, 0b00000, 0b00000, 0b00000, 0b00000, 0b00000, 0b11111),
    "`": (0b01000, 0b00100, 0b00000, 0b00000, 0b00000, 0b00000, 0b00000),
    "a": (0b00000, 0b00000, 0b01110, 0b00001, 0b01111, 0b10001, 0b01111),
    "b": (0b10000, 0b10000, 0b11110, 0b10001, 0b10001, 0b10001, 0b11110),
    "c": (0b00000, 0b00000, 0b01110, 0b10001, 0b10000, 0b10001, 0b01110),
    "d": (0b00001, 0b00001, 0b01111, 0b10001, 0b10001, 0b10001, 0b01111),
    "e": (0b00000, 0b00000, 0b01110, 0b10001, 0b11111, 0b10000, 0b01110),
    "f": (0b00110, 0b01000, 0b01000, 0b11110, 0b01000, 0b01000, 0b01000),
    "g": (0b00000, 0b01111, 0b10001, 0b10001, 0b01111, 0b00001, 0b01110),
    "h": (0b10000, 0b10000, 0b11110, 0b10001, 0b10001, 0b10001, 0b10001),
    "i": (0b00100, 0b00000, 0b01100, 0b00100, 0b00100, 0b00100, 0b01110),
    "j": (0b00010, 0b00000, 0b00110, 0b00010, 0b00010, 0b10010, 0b01100),
    "k": (0b10000, 0b10000, 0b10010, 0b10100, 0b11000, 0b10100, 0b10010),
    "l": (0b01100, 0b00100, 0b00100, 0b00100, 0b00100, 0b00100, 0b01110),
    "m": (0b00000, 0b00000, 0b11010, 0b10101, 0b10101, 0b10101, 0b10001),
    "n": (0b00000, 0b00000, 0b11110, 0b10001, 0b10001, 0b10001, 0b10001),
    "o": (0b00000, 0b00000, 0b01110, 0b10001, 0b10001, 0b10001, 0b01110),
    "p": (0b00000, 0b00000, 0b11110, 0b10001, 0b11110, 0b10000, 0b10000),
    "q": (0b00000, 0b00000, 0b01111, 0b10001, 0b01111, 0b00001, 0b00001),
    "r": (0b00000, 0b00000, 0b10110, 0b11001, 0b10000, 0b10000, 0b10000),
    "s": (0b00000, 0b00000, 0b01111, 0b10000, 0b01110, 0b00001, 0b11110),
    "t": (0b01000, 0b01000, 0b11110, 0b01000, 0b01000, 0b01001, 0b00110),
    "u": (0b00000, 0b00000, 0b10001, 0b10001, 0b10001, 0b10001, 0b01111),
    "v": (0b00000, 0b00000, 0b10001, 0b10001, 0b10001, 0b01010, 0b00100),
    "w": (0b00000, 0b00000, 0b10001, 0b10001, 0b10101, 0b10101, 0b01010),
    "x": (0b00000, 0b00000, 0b10001, 0b01010, 0b00100, 0b01010, 0b10001),
    "y": (0b00000, 0b00000, 0b10001, 0b10001, 0b01111, 0b00001, 0b01110),
    "z": (0b00000, 0b00000, 0b11111, 0b00010, 0b00100, 0b01000, 0b11111),
    "{": (0b00110, 0b00100, 0b00100, 0b01000, 0b00100, 0b00100, 0b00110),
    "|": (0b00100, 0b00100, 0b00100, 0b00100, 0b00100, 0b00100, 0b00100),
    "}": (0b01100, 0b00100, 0b00100, 0b00010, 0b00100, 0b00100, 0b01100),
    "~": (0b00000, 0b00000, 0b01001, 0b10101, 0b10010, 0b00000, 0b00000),
}

GLYPH_WIDTH = 5
GLYPH_HEIGHT = 7


# --------------------------------------------------------------------------
# Raster image
# --------------------------------------------------------------------------


def blend(base: Color, overlay: Color, alpha: float) -> Color:
    """Alpha-composite ``overlay`` over ``base`` (``alpha`` in ``[0, 1]``)."""
    a = max(0.0, min(1.0, float(alpha)))
    return (
        int(round(base[0] + (overlay[0] - base[0]) * a)),
        int(round(base[1] + (overlay[1] - base[1]) * a)),
        int(round(base[2] + (overlay[2] - base[2]) * a)),
    )


class RasterImage:
    """An RGB framebuffer with clipped drawing primitives.

    All coordinates are ``int`` pixels with the origin at the top-left.  Every
    method silently clips instead of raising, so a chart with degenerate layout
    maths still produces a valid image.
    """

    __slots__ = ("width", "height", "pixels")

    def __init__(self, width: int, height: int, background: Color = (0, 0, 0)) -> None:
        self.width = max(1, int(width))
        self.height = max(1, int(height))
        self.pixels = bytearray(self.width * self.height * 3)
        self.fill_rect(0, 0, self.width, self.height, background)

    # -- primitives --------------------------------------------------------

    def set_pixel(self, x: int, y: int, color: Color) -> None:
        """Write one pixel, ignoring coordinates outside the framebuffer."""
        x = int(x)
        y = int(y)
        if 0 <= x < self.width and 0 <= y < self.height:
            offset = (y * self.width + x) * 3
            self.pixels[offset] = color[0]
            self.pixels[offset + 1] = color[1]
            self.pixels[offset + 2] = color[2]

    def get_pixel(self, x: int, y: int) -> Color:
        x = int(x)
        y = int(y)
        if 0 <= x < self.width and 0 <= y < self.height:
            offset = (y * self.width + x) * 3
            return (
                self.pixels[offset],
                self.pixels[offset + 1],
                self.pixels[offset + 2],
            )
        return (0, 0, 0)

    def fill_rect(self, x: int, y: int, width: int, height: int, color: Color) -> None:
        """Fill an axis-aligned rectangle, clipped to the framebuffer."""
        x0 = max(0, int(x))
        y0 = max(0, int(y))
        x1 = min(self.width, int(x) + int(width))
        y1 = min(self.height, int(y) + int(height))
        if x1 <= x0 or y1 <= y0:
            return
        row = bytes(color) * (x1 - x0)
        span = (x1 - x0) * 3
        for yy in range(y0, y1):
            start = (yy * self.width + x0) * 3
            self.pixels[start : start + span] = row

    def fill_rect_blend(
        self, x: int, y: int, width: int, height: int, color: Color, alpha: float
    ) -> None:
        """Alpha-fill a rectangle over whatever is already drawn."""
        x0 = max(0, int(x))
        y0 = max(0, int(y))
        x1 = min(self.width, int(x) + int(width))
        y1 = min(self.height, int(y) + int(height))
        if x1 <= x0 or y1 <= y0:
            return
        a = max(0.0, min(1.0, float(alpha)))
        inv = 1.0 - a
        r, g, b = color
        for yy in range(y0, y1):
            offset = (yy * self.width + x0) * 3
            for _ in range(x1 - x0):
                self.pixels[offset] = int(self.pixels[offset] * inv + r * a)
                self.pixels[offset + 1] = int(self.pixels[offset + 1] * inv + g * a)
                self.pixels[offset + 2] = int(self.pixels[offset + 2] * inv + b * a)
                offset += 3

    def draw_hline(self, x: int, y: int, length: int, color: Color) -> None:
        self.fill_rect(x, y, length, 1, color)

    def draw_vline(self, x: int, y: int, length: int, color: Color) -> None:
        self.fill_rect(x, y, 1, length, color)

    def draw_line(self, x0: int, y0: int, x1: int, y1: int, color: Color) -> None:
        """Bresenham line, clipped pixel by pixel."""
        for px, py in self._line_points(x0, y0, x1, y1):
            self.set_pixel(px, py, color)

    def draw_dashed_line(
        self,
        x0: int,
        y0: int,
        x1: int,
        y1: int,
        color: Color,
        *,
        dash: int = 6,
        gap: int = 4,
    ) -> None:
        """Bresenham line drawn with an on/off pattern (used for stops/targets)."""
        period = max(1, dash + gap)
        for index, (px, py) in enumerate(self._line_points(x0, y0, x1, y1)):
            if index % period < dash:
                self.set_pixel(px, py, color)

    def draw_polyline(self, points: Iterable[tuple[int, int]], color: Color) -> None:
        """Connect consecutive points; ``None`` gaps are the caller's problem."""
        previous: tuple[int, int] | None = None
        for point in points:
            if point is None:
                previous = None
                continue
            if previous is not None:
                self.draw_line(previous[0], previous[1], point[0], point[1], color)
            else:
                self.set_pixel(point[0], point[1], color)
            previous = point

    def draw_rect_outline(
        self, x: int, y: int, width: int, height: int, color: Color
    ) -> None:
        self.draw_hline(x, y, width, color)
        self.draw_hline(x, y + height - 1, width, color)
        self.draw_vline(x, y, height, color)
        self.draw_vline(x + width - 1, y, height, color)

    @staticmethod
    def _line_points(x0: int, y0: int, x1: int, y1: int) -> list[tuple[int, int]]:
        x0, y0, x1, y1 = int(x0), int(y0), int(x1), int(y1)
        points: list[tuple[int, int]] = []
        dx = abs(x1 - x0)
        dy = -abs(y1 - y0)
        sx = 1 if x0 < x1 else -1
        sy = 1 if y0 < y1 else -1
        error = dx + dy
        x, y = x0, y0
        while True:
            points.append((x, y))
            if x == x1 and y == y1:
                break
            doubled = 2 * error
            if doubled >= dy:
                error += dy
                x += sx
            if doubled <= dx:
                error += dx
                y += sy
        return points

    # -- text --------------------------------------------------------------

    @staticmethod
    def text_width(text: str, scale: int = 1, spacing: int = 1) -> int:
        """Pixel width of ``text`` when drawn at ``scale``."""
        if not text:
            return 0
        advance = (GLYPH_WIDTH + spacing) * scale
        return advance * len(text) - spacing * scale

    @staticmethod
    def text_height(scale: int = 1) -> int:
        return GLYPH_HEIGHT * scale

    def draw_text(
        self,
        x: int,
        y: int,
        text: str,
        color: Color,
        *,
        scale: int = 1,
        spacing: int = 1,
    ) -> None:
        """Draw ASCII text with the built-in 5x7 font.

        Unknown characters (including any non-ASCII) render as a blank advance
        rather than raising, so an odd symbol name can never break a chart.
        """
        scale = max(1, int(scale))
        advance = (GLYPH_WIDTH + spacing) * scale
        cursor = int(x)
        for character in str(text):
            glyph = FONT_5X7.get(character)
            if glyph is None:
                cursor += advance
                continue
            for row_index, row_bits in enumerate(glyph):
                if row_bits == 0:
                    continue
                column = 0
                while column < GLYPH_WIDTH:
                    if row_bits & (1 << (GLYPH_WIDTH - 1 - column)):
                        run = 1
                        while (
                            column + run < GLYPH_WIDTH
                            and row_bits & (1 << (GLYPH_WIDTH - 1 - column - run))
                        ):
                            run += 1
                        self.fill_rect(
                            cursor + column * scale,
                            int(y) + row_index * scale,
                            run * scale,
                            scale,
                            color,
                        )
                        column += run
                    else:
                        column += 1
            cursor += advance

    def draw_text_right(
        self,
        x_right: int,
        y: int,
        text: str,
        color: Color,
        *,
        scale: int = 1,
        spacing: int = 1,
    ) -> None:
        """Right-align text so its last pixel lands on ``x_right``."""
        self.draw_text(
            int(x_right) - self.text_width(text, scale, spacing),
            y,
            text,
            color,
            scale=scale,
            spacing=spacing,
        )

    def draw_text_center(
        self,
        x_center: int,
        y: int,
        text: str,
        color: Color,
        *,
        scale: int = 1,
        spacing: int = 1,
    ) -> None:
        self.draw_text(
            int(x_center) - self.text_width(text, scale, spacing) // 2,
            y,
            text,
            color,
            scale=scale,
            spacing=spacing,
        )

    # -- output ------------------------------------------------------------

    def to_png(self, *, level: int = 6) -> bytes:
        return encode_png(self.width, self.height, self.pixels, level=level)


# --------------------------------------------------------------------------
# PNG encoder
# --------------------------------------------------------------------------


def _chunk(tag: bytes, payload: bytes) -> bytes:
    """One PNG chunk: length, tag, payload, CRC32 over tag+payload."""
    return (
        struct.pack(">I", len(payload))
        + tag
        + payload
        + struct.pack(">I", binascii.crc32(tag + payload) & 0xFFFFFFFF)
    )


def encode_png(width: int, height: int, pixels: bytes | bytearray, *, level: int = 6) -> bytes:
    """Encode an 8-bit RGB framebuffer as PNG bytes.

    Structure: signature, ``IHDR`` (colour type 2, bit depth 8, no interlace),
    one ``IDAT`` holding a :mod:`zlib` stream of ``filter 0`` scanlines, then
    ``IEND``.  ``pixels`` must be ``width * height * 3`` bytes of RGB in
    row-major order; a short or long buffer is a programming error and raises
    :class:`ValueError` rather than emitting a corrupt file.
    """
    width = int(width)
    height = int(height)
    expected = width * height * 3
    if len(pixels) != expected:
        raise ValueError(
            f"pixel buffer is {len(pixels)} bytes, expected {expected} for {width}x{height} RGB"
        )
    stride = width * 3
    raw = bytearray(height * (1 + stride))
    cursor = 0
    for y in range(height):
        raw[cursor] = 0  # filter type 0 (None) on every scanline
        cursor += 1
        start = y * stride
        raw[cursor : cursor + stride] = pixels[start : start + stride]
        cursor += stride
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", header)
        + _chunk(b"IDAT", zlib.compress(bytes(raw), level))
        + _chunk(b"IEND", b"")
    )


# --------------------------------------------------------------------------
# Chart data structures
# --------------------------------------------------------------------------


@dataclass(slots=True)
class ChartTarget:
    """One take-profit level drawn as a green line."""

    r: float = 0.0
    price: Decimal | None = None
    close_pct: float = 0.0

    @classmethod
    def coerce(cls, value: Any) -> "ChartTarget":
        if isinstance(value, ChartTarget):
            return value
        if isinstance(value, dict):
            price = value.get("price")
            return cls(
                r=float(value.get("r", 0.0) or 0.0),
                price=to_decimal(price) if price is not None else None,
                close_pct=float(value.get("close_pct", 0.0) or 0.0),
            )
        if isinstance(value, (tuple, list)) and len(value) >= 2:
            return cls(
                r=float(value[0]),
                price=to_decimal(value[1]),
                close_pct=float(value[2]) if len(value) > 2 else 0.0,
            )
        raise TypeError(f"cannot interpret {value!r} as a ChartTarget")

    def to_dict(self) -> dict[str, Any]:
        return {
            "r": self.r,
            "price": format(self.price, "f") if self.price is not None else None,
            "close_pct": self.close_pct,
        }


@dataclass(slots=True)
class ChartOverlays:
    """Indicator series to draw, aligned to the bars handed to ``render_chart``.

    Every field is optional: ``None`` means "not supplied", in which case
    :func:`render_chart` computes that overlay from the bars (EMA20, EMA50, VWAP
    and Bollinger 20/2).  Supplying a list replaces the computed series, which is
    what the backtester does when it wants the *point-in-time* values it actually
    traded on rather than a recomputation.
    """

    ema20: list[Decimal | None] | None = None
    ema50: list[Decimal | None] | None = None
    vwap: list[Decimal | None] | None = None
    bb_upper: list[Decimal | None] | None = None
    bb_middle: list[Decimal | None] | None = None
    bb_lower: list[Decimal | None] | None = None
    volume: list[Decimal | None] | None = None
    show_bollinger: bool = True

    @classmethod
    def coerce(cls, value: Any) -> "ChartOverlays":
        if value is None:
            return cls()
        if isinstance(value, ChartOverlays):
            return value
        if isinstance(value, dict):
            bollinger_block = value.get("bollinger") or {}
            return cls(
                ema20=value.get("ema20"),
                ema50=value.get("ema50"),
                vwap=value.get("vwap"),
                bb_upper=value.get("bb_upper", bollinger_block.get("upper")),
                bb_middle=value.get("bb_middle", bollinger_block.get("middle")),
                bb_lower=value.get("bb_lower", bollinger_block.get("lower")),
                volume=value.get("volume"),
                show_bollinger=bool(value.get("show_bollinger", True)),
            )
        raise TypeError(f"cannot interpret {value!r} as ChartOverlays")

    def to_dict(self) -> dict[str, Any]:
        def render(series: list[Decimal | None] | None) -> list[dict[str, Any]] | None:
            if series is None:
                return None
            return [
                {"index": i, "value": format(v, "f") if v is not None else None}
                for i, v in enumerate(series)
            ]

        return {
            "ema20": render(self.ema20),
            "ema50": render(self.ema50),
            "vwap": render(self.vwap),
            "bollinger": {
                "upper": render(self.bb_upper),
                "middle": render(self.bb_middle),
                "lower": render(self.bb_lower),
            },
            "show_bollinger": self.show_bollinger,
        }


@dataclass(slots=True)
class ChartPlan:
    """The trade plan drawn onto the chart: zone, stop, targets, trigger.

    Mirrors the ``plan`` object of the frozen API contract
    (:file:`docs/API_CONTRACT.md` section 4) so the PNG and the web chart show
    the same levels.
    """

    plan_id: str = ""
    state: str = ""
    direction: str = "LONG"
    setup: str = ""
    entry_zone: tuple[Decimal, Decimal] | None = None
    stop_loss: Decimal | None = None
    take_profits: list[ChartTarget] = field(default_factory=list)
    trigger: str = ""
    leverage: int = 0
    margin_pct: Decimal | None = None
    loss_at_stop_usdt: Decimal | None = None

    @classmethod
    def coerce(cls, value: Any) -> "ChartPlan | None":
        if value is None:
            return None
        if isinstance(value, ChartPlan):
            return value
        if isinstance(value, dict):
            zone = value.get("entry_zone")
            entry_zone: tuple[Decimal, Decimal] | None = None
            if zone and len(zone) >= 2:
                entry_zone = (to_decimal(zone[0]), to_decimal(zone[1]))
            stop = value.get("stop_loss")
            trigger = value.get("trigger")
            trigger_text = ""
            if isinstance(trigger, dict):
                trigger_text = " ".join(
                    str(trigger.get(k, "")) for k in ("type", "timeframe", "price") if trigger.get(k)
                )
            elif trigger:
                trigger_text = str(trigger)
            margin = value.get("margin_pct")
            loss = value.get("loss_at_stop_usdt")
            return cls(
                plan_id=str(value.get("plan_id", "") or ""),
                state=str(value.get("state", "") or ""),
                direction=str(value.get("direction", "LONG") or "LONG").upper(),
                setup=str(value.get("setup", "") or ""),
                entry_zone=entry_zone,
                stop_loss=to_decimal(stop) if stop is not None else None,
                take_profits=[ChartTarget.coerce(t) for t in value.get("take_profits", []) or []],
                trigger=trigger_text,
                leverage=int(value.get("leverage", 0) or 0),
                margin_pct=to_decimal(margin) if margin is not None else None,
                loss_at_stop_usdt=to_decimal(loss) if loss is not None else None,
            )
        raise TypeError(f"cannot interpret {value!r} as ChartPlan")

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan_id": self.plan_id,
            "state": self.state,
            "direction": self.direction,
            "setup": self.setup,
            "entry_zone": [format(p, "f") for p in self.entry_zone] if self.entry_zone else None,
            "stop_loss": format(self.stop_loss, "f") if self.stop_loss is not None else None,
            "take_profits": [t.to_dict() for t in self.take_profits],
            "trigger": self.trigger,
            "leverage": self.leverage,
            "margin_pct": format(self.margin_pct, "f") if self.margin_pct is not None else None,
            "loss_at_stop_usdt": format(self.loss_at_stop_usdt, "f")
            if self.loss_at_stop_usdt is not None
            else None,
        }


@dataclass(slots=True)
class ChartMarker:
    """A trade event pinned to a bar: entry, exit, stop fill or target fill."""

    time: datetime
    type: str = "ENTRY"
    side: str = "LONG"
    price: Decimal | None = None
    label: str = ""
    qty: Decimal | None = None

    @classmethod
    def coerce(cls, value: Any) -> "ChartMarker":
        if isinstance(value, ChartMarker):
            return value
        if isinstance(value, dict):
            raw_time = value.get("time")
            if isinstance(raw_time, datetime):
                moment = raw_time
            elif isinstance(raw_time, (int, float)):
                moment = datetime.fromtimestamp(float(raw_time) / 1000.0, tz=UTC)
            else:
                moment = datetime.fromisoformat(str(raw_time).replace("Z", "+00:00"))
            price = value.get("price")
            qty = value.get("qty")
            return cls(
                time=moment,
                type=str(value.get("type", "ENTRY") or "ENTRY").upper(),
                side=str(value.get("side", "LONG") or "LONG").upper(),
                price=to_decimal(price) if price is not None else None,
                label=str(value.get("label", "") or ""),
                qty=to_decimal(qty) if qty is not None else None,
            )
        raise TypeError(f"cannot interpret {value!r} as a ChartMarker")

    def to_dict(self) -> dict[str, Any]:
        return {
            "time": self.time.isoformat().replace("+00:00", "Z"),
            "type": self.type,
            "side": self.side,
            "price": format(self.price, "f") if self.price is not None else None,
            "label": self.label,
            "qty": format(self.qty, "f") if self.qty is not None else None,
        }


# --------------------------------------------------------------------------
# Layout
# --------------------------------------------------------------------------


@dataclass(slots=True)
class _Layout:
    plot_x0: int
    plot_x1: int
    price_y0: int
    price_y1: int
    volume_y0: int
    volume_y1: int
    axis_label_x: int
    time_label_y: int
    footer_y0: int
    title_y: int
    subtitle_y: int


def _layout(width: int, height: int) -> _Layout:
    """Proportional multi-panel layout that scales with the requested size."""
    title_h = max(24, int(height * 0.05))
    footer_h = max(56, int(height * 0.14))
    time_axis_h = max(14, int(height * 0.025))
    axis_w = max(72, int(width * 0.082))
    plot_x0 = max(6, int(width * 0.006))
    plot_x1 = width - axis_w - plot_x0
    top = title_h + max(4, int(height * 0.012))
    bottom = height - footer_h - time_axis_h - max(4, int(height * 0.01))
    usable = max(80, bottom - top)
    volume_h = max(36, int(usable * 0.17))
    gap = max(4, int(height * 0.012))
    price_y1 = bottom - volume_h - gap
    return _Layout(
        plot_x0=plot_x0,
        plot_x1=plot_x1,
        price_y0=top,
        price_y1=max(top + 40, price_y1),
        volume_y0=max(top + 60, price_y1 + gap),
        volume_y1=bottom,
        axis_label_x=width - plot_x0,
        time_label_y=bottom + max(2, int(height * 0.006)),
        footer_y0=height - footer_h,
        title_y=max(4, int(height * 0.012)),
        subtitle_y=max(4, int(height * 0.012)) + max(9, int(height * 0.021)),
    )


def _price_format(value: Decimal | int | float | str) -> str:
    """Compact price label: 2 decimals above 100, more precision below 1.

    Accepts any numeric input and coerces through :func:`neeldesk.money.to_decimal`
    so that a caller passing a plain ``int`` or a string price cannot crash the
    renderer.  Prices reach this function from plans, overlays and markers, and a
    rendering failure must never take down the engine that is drawing a chart for
    a live position.
    """
    from neeldesk.money import to_decimal

    value = to_decimal(value)
    magnitude = abs(value)
    if magnitude >= Decimal("1000"):
        return format(value.quantize(Decimal("0.1")), "f")
    if magnitude >= Decimal("100"):
        return format(value.quantize(Decimal("0.01")), "f")
    if magnitude >= Decimal("1"):
        return format(value.quantize(Decimal("0.001")), "f")
    if magnitude >= Decimal("0.01"):
        return format(value.quantize(Decimal("0.00001")), "f")
    return format(value.quantize(Decimal("0.0000001")), "f")


def _time_format(moment: datetime, span_hours: float, timeframe: str) -> str:
    local = moment.astimezone(UTC)
    if timeframe in {"1d", "3d", "1w"} or span_hours > 24 * 30:
        return local.strftime("%Y-%m-%d")
    if span_hours > 48:
        return local.strftime("%m-%d %H:%M")
    return local.strftime("%H:%M")


def _regime_text(regime: Any) -> str:
    """Duck-typed regime label: accepts ``Regime``, ``RegimeResult`` or ``str``."""
    if regime is None:
        return ""
    inner = getattr(regime, "regime", None)
    if inner is not None:
        return str(getattr(inner, "value", inner))
    return str(getattr(regime, "value", regime))


def _regime_color(label: str) -> Color:
    mapping = {
        "TREND_UP": PALETTE["regime_trend_up"],
        "TREND_DOWN": PALETTE["regime_trend_down"],
        "RANGE": PALETTE["regime_range"],
        "SQUEEZE": PALETTE["regime_squeeze"],
        "SHOCK": PALETTE["regime_shock"],
    }
    return mapping.get(label.upper(), PALETTE["subtitle"])


def _as_decimal_series(series: Sequence[Any] | None, length: int) -> list[Decimal | None] | None:
    if series is None:
        return None
    out: list[Decimal | None] = []
    for value in series[:length]:
        out.append(None if value is None else to_decimal(value))
    while len(out) < length:
        out.append(None)
    return out


# --------------------------------------------------------------------------
# Chart
# --------------------------------------------------------------------------


def render_chart(
    bars: Sequence[Bar],
    *,
    symbol: str,
    timeframe: str,
    width: int = 1280,
    height: int = 720,
    overlays: ChartOverlays | dict[str, Any] | None = None,
    plan: ChartPlan | dict[str, Any] | None = None,
    markers: Sequence[ChartMarker | dict[str, Any]] = (),
    regime: Any = None,
    as_of: datetime | None = None,
    title_suffix: str = "",
) -> bytes:
    """Render an OHLCV chart to PNG bytes.  Pure, deterministic, no I/O.

    Draws, in order: dark background and panels, price gridlines with axis
    labels, the shaded entry zone, Bollinger bands, candles with wicks, the
    EMA20/EMA50/VWAP polylines, the dashed red stop, green take-profit lines,
    entry/exit/stop/target markers, a volume sub-panel, time labels, and a
    title plus legend/footer block.

    * ``overlays=None`` computes EMA20/EMA50/VWAP/Bollinger(20, 2) from ``bars``.
    * ``plan`` and ``markers`` accept either the dataclasses or the plain dicts
      of the API contract.
    * ``regime`` accepts a :class:`neeldesk.config.Regime`, a
      :class:`neeldesk.data.regime.RegimeResult` or a plain string.
    * ``as_of`` defaults to the last bar's timestamp, so the image never depends
      on the wall clock and two renders of the same data are byte-identical.

    At most ``(plot width / 2)`` bars are drawn; a longer sequence is truncated
    to its most recent bars.  Empty input still returns a valid PNG showing a
    "no data" notice rather than raising.
    """
    width = max(240, int(width))
    height = max(160, int(height))
    image = RasterImage(width, height, PALETTE["background"])
    layout = _layout(width, height)
    visible = [b for b in bars if b is not None]

    regime_label = _regime_text(regime)
    resolved_overlays = ChartOverlays.coerce(overlays)
    resolved_plan = ChartPlan.coerce(plan)
    resolved_markers = [ChartMarker.coerce(m) for m in (markers or [])]

    _draw_title(
        image,
        layout,
        width=width,
        symbol=symbol,
        timeframe=timeframe,
        regime_label=regime_label,
        title_suffix=title_suffix,
        as_of=as_of,
        last_bar=visible[-1] if visible else None,
    )

    if not visible:
        image.fill_rect(
            layout.plot_x0, layout.price_y0, layout.plot_x1 - layout.plot_x0,
            layout.volume_y1 - layout.price_y0, PALETTE["panel"],
        )
        image.draw_text_center(
            (layout.plot_x0 + layout.plot_x1) // 2,
            (layout.price_y0 + layout.price_y1) // 2,
            "NO CANDLE DATA",
            PALETTE["no_data"],
            scale=2,
        )
        _draw_footer(
            image, layout, width=width, overlays=resolved_overlays, plan=None,
            series=None, bars=visible, regime_label=regime_label, note="no bars supplied",
        )
        return image.to_png()

    plot_width = max(40, layout.plot_x1 - layout.plot_x0)
    max_bars = max(10, plot_width // 2)
    if len(visible) > max_bars:
        visible = visible[-max_bars:]
    count = len(visible)

    # Overlay series must be sliced identically to the bars, so a caller-supplied
    # series is trimmed from the same end.
    def _align(series: list[Decimal | None] | None) -> list[Decimal | None] | None:
        if series is None:
            return None
        return series[-count:] if len(series) >= count else [None] * (count - len(series)) + series

    ema20_series = _as_decimal_series(
        _align(resolved_overlays.ema20) if resolved_overlays.ema20 is not None
        else ema([b.close for b in visible], 20),
        count,
    )
    ema50_series = _as_decimal_series(
        _align(resolved_overlays.ema50) if resolved_overlays.ema50 is not None
        else ema([b.close for b in visible], 50),
        count,
    )
    vwap_series = _as_decimal_series(
        _align(resolved_overlays.vwap) if resolved_overlays.vwap is not None
        else vwap(visible),
        count,
    )
    bb_upper_calc, bb_middle_calc, bb_lower_calc, _ = bollinger(visible, 20, Decimal("2.0"))
    bb_upper = _as_decimal_series(
        _align(resolved_overlays.bb_upper) if resolved_overlays.bb_upper is not None
        else bb_upper_calc,
        count,
    )
    bb_middle = _as_decimal_series(
        _align(resolved_overlays.bb_middle) if resolved_overlays.bb_middle is not None
        else bb_middle_calc,
        count,
    )
    bb_lower = _as_decimal_series(
        _align(resolved_overlays.bb_lower) if resolved_overlays.bb_lower is not None
        else bb_lower_calc,
        count,
    )

    # -- price scale -------------------------------------------------------
    lows = [b.low for b in visible]
    highs = [b.high for b in visible]
    price_min = min(lows)
    price_max = max(highs)
    for series in (ema20_series, ema50_series, vwap_series, bb_upper, bb_lower):
        for value in series or []:
            if value is not None:
                price_min = min(price_min, value)
                price_max = max(price_max, value)
    if resolved_plan is not None:
        for level in _plan_levels(resolved_plan):
            price_min = min(price_min, level)
            price_max = max(price_max, level)
    for marker in resolved_markers:
        if marker.price is not None:
            price_min = min(price_min, marker.price)
            price_max = max(price_max, marker.price)
    if price_max <= price_min:
        # A perfectly flat series: open a symmetric window so the line is centred.
        pad = max(abs(price_min) * Decimal("0.001"), Decimal("0.01"))
        price_min -= pad
        price_max += pad
    else:
        pad = (price_max - price_min) * Decimal("0.06")
        price_min -= pad
        price_max += pad
    price_span = price_max - price_min

    slot = plot_width / count
    body_width = max(1, min(14, int(slot * 0.62)))

    def x_for(index: int) -> int:
        return int(layout.plot_x0 + (index + 0.5) * slot)

    def y_for(price: Decimal) -> int:
        # Defensive coercion: a caller may hand us a plain int, float or string
        # price (a plan built by hand, a marker from JSON).  Rendering must not
        # fail on that, so every price funnels through to_decimal here.
        from neeldesk.money import to_decimal

        price = to_decimal(price)
        ratio = (price_max - price) / price_span
        return int(layout.price_y0 + ratio * (layout.price_y1 - layout.price_y0))

    # -- panels ------------------------------------------------------------
    image.fill_rect(
        layout.plot_x0 - 1,
        layout.price_y0 - 1,
        layout.plot_x1 - layout.plot_x0 + 2,
        layout.price_y1 - layout.price_y0 + 2,
        PALETTE["panel"],
    )
    image.fill_rect(
        layout.plot_x0 - 1,
        layout.volume_y0 - 1,
        layout.plot_x1 - layout.plot_x0 + 2,
        layout.volume_y1 - layout.volume_y0 + 2,
        PALETTE["panel"],
    )

    # -- gridlines ---------------------------------------------------------
    grid_lines = 6
    for step in range(grid_lines + 1):
        price = price_max - price_span * Decimal(step) / Decimal(grid_lines)
        y = y_for(price)
        if not (layout.price_y0 <= y <= layout.price_y1):
            continue
        image.draw_hline(layout.plot_x0, y, layout.plot_x1 - layout.plot_x0, PALETTE["grid"])
        image.draw_text_right(
            layout.axis_label_x, y - 3, _price_format(price), PALETTE["axis_text"]
        )
    image.draw_hline(
        layout.plot_x0,
        layout.price_y1,
        layout.plot_x1 - layout.plot_x0,
        PALETTE["panel_border"],
    )

    # -- shaded entry zone (under the candles) -----------------------------
    if resolved_plan is not None and resolved_plan.entry_zone is not None:
        # Coerce once, here, so every later use is guaranteed Decimal.
        from neeldesk.money import to_decimal as _td

        resolved_plan.entry_zone = (
            _td(resolved_plan.entry_zone[0]),
            _td(resolved_plan.entry_zone[1]),
        )
        if resolved_plan.stop_loss is not None:
            resolved_plan.stop_loss = _td(resolved_plan.stop_loss)
        low, high = resolved_plan.entry_zone
        y_top = y_for(max(low, high))
        y_bottom = y_for(min(low, high))
        zone_height = max(2, y_bottom - y_top)
        image.fill_rect_blend(
            layout.plot_x0,
            y_top,
            layout.plot_x1 - layout.plot_x0,
            zone_height,
            PALETTE["entry_zone"],
            0.30,
        )
        image.draw_hline(
            layout.plot_x0, y_top, layout.plot_x1 - layout.plot_x0, PALETTE["entry_zone"]
        )
        image.draw_hline(
            layout.plot_x0, y_bottom, layout.plot_x1 - layout.plot_x0, PALETTE["entry_zone"]
        )

    # -- Bollinger bands ---------------------------------------------------
    if resolved_overlays.show_bollinger and bb_upper and bb_lower:
        upper_points = [(x_for(i), y_for(v)) for i, v in enumerate(bb_upper) if v is not None]
        lower_points = [(x_for(i), y_for(v)) for i, v in enumerate(bb_lower) if v is not None]
        image.draw_polyline(upper_points, PALETTE["bb"])
        image.draw_polyline(lower_points, PALETTE["bb"])
        if bb_middle:
            middle_points = [
                (x_for(i), y_for(v)) for i, v in enumerate(bb_middle) if v is not None
            ]
            image.draw_polyline(middle_points, blend(PALETTE["bb"], PALETTE["panel"], 0.45))

    # -- candles -----------------------------------------------------------
    for index, bar in enumerate(visible):
        x = x_for(index)
        bullish = bar.close >= bar.open
        color = PALETTE["bull"] if bullish else PALETTE["bear"]
        wick_color = PALETTE["wick"]
        y_high = y_for(bar.high)
        y_low = y_for(bar.low)
        image.draw_vline(x, y_high, max(1, y_low - y_high), wick_color)
        y_open = y_for(bar.open)
        y_close = y_for(bar.close)
        top = min(y_open, y_close)
        bottom = max(y_open, y_close)
        body_height = max(1, bottom - top)
        image.fill_rect(x - body_width // 2, top, body_width, body_height, color)

    # -- overlay polylines -------------------------------------------------
    for series, key in (
        (ema20_series, "ema20"),
        (ema50_series, "ema50"),
        (vwap_series, "vwap"),
    ):
        if not series:
            continue
        points = [(x_for(i), y_for(v)) for i, v in enumerate(series) if v is not None]
        image.draw_polyline(points, PALETTE[key])

    # -- plan levels -------------------------------------------------------
    if resolved_plan is not None:
        if resolved_plan.stop_loss is not None:
            y = y_for(resolved_plan.stop_loss)
            if layout.price_y0 <= y <= layout.price_y1:
                image.draw_dashed_line(
                    layout.plot_x0, y, layout.plot_x1, y, PALETTE["stop"], dash=7, gap=5
                )
                label = f"STOP {_price_format(resolved_plan.stop_loss)}"
                image.draw_text(
                    layout.plot_x0 + 4, y + 3, label, PALETTE["stop"], scale=1
                )
        for target in resolved_plan.take_profits:
            if target.price is None:
                continue
            y = y_for(target.price)
            if not (layout.price_y0 <= y <= layout.price_y1):
                continue
            image.draw_dashed_line(
                layout.plot_x0, y, layout.plot_x1, y, PALETTE["target"], dash=4, gap=6
            )
            text = f"TP {target.r:g}R {_price_format(target.price)}"
            image.draw_text_right(
                layout.plot_x1 - 4, y - 10, text, PALETTE["target"], scale=1
            )
        if resolved_plan.entry_zone is not None:
            low, high = resolved_plan.entry_zone
            y = y_for((low + high) / 2)
            image.draw_text(
                layout.plot_x0 + 4,
                max(layout.price_y0 + 2, y - 10),
                f"ENTRY {_price_format(low)}-{_price_format(high)}",
                PALETTE["entry_zone"],
                scale=1,
            )

    # -- markers -----------------------------------------------------------
    time_to_index = {bar.time: i for i, bar in enumerate(visible)}
    for marker in resolved_markers:
        index = time_to_index.get(marker.time)
        if index is None:
            # Nearest bar by timestamp keeps markers visible when the caller
            # passes a slightly different (e.g. open vs close) timestamp.
            index = _nearest_index(visible, marker.time)
        if index is None:
            continue
        price = marker.price if marker.price is not None else visible[index].close
        _draw_marker(image, layout, x_for(index), y_for(price), marker)

    # -- volume sub-panel --------------------------------------------------
    volumes = [b.volume for b in visible]
    volume_max = max(volumes) if volumes else ZERO
    if volume_max > ZERO:
        volume_height = layout.volume_y1 - layout.volume_y0
        for index, bar in enumerate(visible):
            if bar.volume <= ZERO:
                continue
            ratio = bar.volume / volume_max
            bar_height = max(1, int(ratio * (volume_height - 2)))
            color = PALETTE["volume_up"] if bar.close >= bar.open else PALETTE["volume_down"]
            image.fill_rect(
                x_for(index) - body_width // 2,
                layout.volume_y1 - bar_height,
                body_width,
                bar_height,
                color,
            )
    image.draw_text(
        layout.plot_x0 + 4,
        layout.volume_y0 + 3,
        f"VOLUME  max {_compact(volume_max)}",
        PALETTE["axis_text"],
        scale=1,
    )
    image.draw_hline(
        layout.plot_x0,
        layout.volume_y1,
        layout.plot_x1 - layout.plot_x0,
        PALETTE["panel_border"],
    )

    # -- time labels -------------------------------------------------------
    first_time = visible[0].time
    last_time = visible[-1].time
    span_hours = max(0.0, (last_time - first_time).total_seconds() / 3600.0)
    tick_count = min(7, max(2, count))
    step_index = max(1, (count - 1) // tick_count) if count > 1 else 1
    last_label_x = -10_000
    for index in range(0, count, step_index):
        x = x_for(index)
        if x - last_label_x < 62:
            continue
        label = _time_format(visible[index].time, span_hours, timeframe)
        image.draw_text_center(x, layout.time_label_y, label, PALETTE["axis_text"])
        image.draw_vline(x, layout.price_y1, layout.volume_y1 - layout.price_y1, PALETTE["grid"])
        last_label_x = x
    if count > 1:
        final_x = x_for(count - 1)
        if final_x - last_label_x >= 62:
            image.draw_text_center(
                final_x,
                layout.time_label_y,
                _time_format(visible[-1].time, span_hours, timeframe),
                PALETTE["axis_text"],
            )

    _draw_footer(
        image,
        layout,
        width=width,
        overlays=resolved_overlays,
        plan=resolved_plan,
        series={
            "ema20": ema20_series,
            "ema50": ema50_series,
            "vwap": vwap_series,
            "bb_upper": bb_upper,
            "bb_lower": bb_lower,
        },
        bars=visible,
        regime_label=regime_label,
        note="",
    )
    return image.to_png()


def _plan_levels(plan: ChartPlan) -> list[Decimal]:
    levels: list[Decimal] = []
    if plan.entry_zone is not None:
        levels.extend([plan.entry_zone[0], plan.entry_zone[1]])
    if plan.stop_loss is not None:
        levels.append(plan.stop_loss)
    levels.extend(t.price for t in plan.take_profits if t.price is not None)
    return levels


def _nearest_index(bars: Sequence[Bar], moment: datetime) -> int | None:
    if not bars:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    best_index = 0
    best_delta = None
    for index, bar in enumerate(bars):
        delta = abs((bar.time - moment).total_seconds())
        if best_delta is None or delta < best_delta:
            best_delta = delta
            best_index = index
    return best_index


def _compact(value: Decimal) -> str:
    magnitude = abs(value)
    if magnitude >= Decimal("1000000000"):
        return f"{value / Decimal('1000000000'):.2f}B"
    if magnitude >= Decimal("1000000"):
        return f"{value / Decimal('1000000'):.2f}M"
    if magnitude >= Decimal("1000"):
        return f"{value / Decimal('1000'):.2f}K"
    if magnitude >= Decimal("1"):
        return f"{value:.2f}"
    return f"{value:.6f}"


def _draw_marker(
    image: RasterImage,
    layout: _Layout,
    x: int,
    y: int,
    marker: ChartMarker,
) -> None:
    """Draw one marker glyph: a triangle for entries/targets, a cross for exits."""
    kind = marker.type.upper()
    if kind == "ENTRY":
        color = PALETTE["marker_entry"]
    elif kind == "EXIT":
        color = PALETTE["marker_exit"]
    elif kind == "STOP":
        color = PALETTE["marker_stop"]
    elif kind == "TARGET":
        color = PALETTE["marker_target"]
    else:
        color = PALETTE["marker_exit"]

    long_side = marker.side.upper() != "SHORT"
    size = 6
    if kind in {"ENTRY", "TARGET"}:
        # Triangle pointing in the direction of the trade.
        for offset in range(size):
            width = 2 * (size - offset) - 1
            row = y + (offset if long_side else -offset)
            image.fill_rect(x - width // 2, row, max(1, width), 1, color)
    else:
        for offset in range(-size, size + 1):
            image.set_pixel(x + offset, y + offset, color)
            image.set_pixel(x + offset, y - offset, color)

    label = marker.label or kind
    if marker.qty is not None:
        label = f"{label} {_compact(marker.qty)}"
    text_y = y + 8 if long_side else y - 16
    text_y = max(layout.price_y0 + 1, min(layout.price_y1 - 8, text_y))
    image.draw_text_center(x, text_y, label, color)


def _draw_title(
    image: RasterImage,
    layout: _Layout,
    *,
    width: int,
    symbol: str,
    timeframe: str,
    regime_label: str,
    title_suffix: str,
    as_of: datetime | None,
    last_bar: Bar | None,
) -> None:
    moment = as_of or (last_bar.time if last_bar is not None else None)
    title = f"{symbol.upper()}  {timeframe}"
    if title_suffix:
        title = f"{title}  {title_suffix}"
    image.draw_text(layout.plot_x0, layout.title_y, title, PALETTE["title"], scale=2)
    right = width - layout.plot_x0
    if regime_label:
        image.draw_text_right(
            right, layout.title_y + 2, regime_label, _regime_color(regime_label), scale=2
        )
    subtitle_parts: list[str] = []
    if moment is not None:
        stamp = moment.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%SZ")
        subtitle_parts.append(f"as of {stamp}")
    if last_bar is not None:
        subtitle_parts.append(f"last {_price_format(last_bar.close)}")
        subtitle_parts.append("closed" if last_bar.closed else "forming")
    if subtitle_parts:
        image.draw_text(
            layout.plot_x0, layout.subtitle_y, "  |  ".join(subtitle_parts), PALETTE["subtitle"]
        )


def _last_defined(series: Sequence[Any] | None) -> Any:
    if not series:
        return None
    for value in reversed(series):
        if value is not None:
            return value
    return None


def _draw_footer(
    image: RasterImage,
    layout: _Layout,
    *,
    width: int,
    overlays: ChartOverlays,
    plan: ChartPlan | None,
    series: dict[str, list[Decimal | None] | None] | None,
    bars: Sequence[Bar],
    regime_label: str,
    note: str,
) -> None:
    """Legend and plan summary beneath the volume panel."""
    x = layout.plot_x0
    y = layout.footer_y0
    image.draw_hline(x, y, width - 2 * layout.plot_x0, PALETTE["panel_border"])
    y += 6

    legend: list[tuple[str, Color, str]] = []
    if series:
        for key, label in (("ema20", "EMA20"), ("ema50", "EMA50"), ("vwap", "VWAP")):
            value = _last_defined(series.get(key))
            if value is not None:
                legend.append((label, PALETTE[key], _price_format(value)))
        upper = _last_defined(series.get("bb_upper"))
        lower = _last_defined(series.get("bb_lower"))
        if upper is not None and lower is not None and upper != ZERO:
            width_pct = (upper - lower) / upper * Decimal("100")
            legend.append(("BB20", PALETTE["bb"], f"{width_pct:.2f}% width"))
    cursor = x
    for label, color, value in legend:
        image.draw_text(cursor, y, label, color)
        cursor += RasterImage.text_width(label) + 6
        image.draw_text(cursor, y, value, PALETTE["subtitle"])
        cursor += RasterImage.text_width(value) + 18
    if legend:
        y += 12

    if plan is not None:
        parts: list[str] = []
        if plan.setup:
            parts.append(plan.setup)
        if plan.state:
            parts.append(plan.state)
        if plan.direction:
            parts.append(plan.direction)
        if plan.entry_zone is not None:
            parts.append(
                f"entry {_price_format(plan.entry_zone[0])}-{_price_format(plan.entry_zone[1])}"
            )
        if plan.stop_loss is not None:
            parts.append(f"stop {_price_format(plan.stop_loss)}")
        if plan.take_profits:
            targets = " ".join(
                f"TP{t.r:g}R={_price_format(t.price)}"
                for t in plan.take_profits
                if t.price is not None
            )
            if targets:
                parts.append(targets)
        if plan.leverage:
            parts.append(f"{plan.leverage}x")
        if plan.margin_pct is not None:
            parts.append(f"margin {plan.margin_pct}%")
        if plan.loss_at_stop_usdt is not None:
            parts.append(f"loss@stop {plan.loss_at_stop_usdt} USDT")
        if plan.trigger:
            parts.append(f"trigger {plan.trigger}")
        if parts:
            image.draw_text(x, y, "PLAN  " + "  |  ".join(parts), PALETTE["title"])
            y += 12

    if bars:
        last = bars[-1]
        first = bars[0]
        change = (
            (last.close - first.close) / first.close * Decimal("100")
            if first.close > ZERO
            else ZERO
        )
        stats = (
            f"BARS {len(bars)}  O {_price_format(first.open)}  H {_price_format(max(b.high for b in bars))}  "
            f"L {_price_format(min(b.low for b in bars))}  C {_price_format(last.close)}  "
            f"chg {change:+.2f}%"
        )
        image.draw_text(x, y, stats, PALETTE["subtitle"])
        y += 12

    if regime_label:
        image.draw_text(x, y, f"REGIME {regime_label}", _regime_color(regime_label))
        y += 12
    if note:
        image.draw_text(x, y, note, PALETTE["no_data"])


def render_chart_data_url(
    bars: Sequence[Bar],
    *,
    symbol: str,
    timeframe: str,
    **kwargs: Any,
) -> str:
    """Render and wrap in a ``data:image/png;base64,...`` URL for LLM vision input.

    Accepts every keyword of :func:`render_chart`.
    """
    import base64

    payload = render_chart(bars, symbol=symbol, timeframe=timeframe, **kwargs)
    return "data:image/png;base64," + base64.b64encode(payload).decode("ascii")


def render_to_file(
    path: str | Path,
    bars: Sequence[Bar],
    *,
    symbol: str,
    timeframe: str,
    **kwargs: Any,
) -> Path:
    """Render to ``path`` and return the resolved :class:`~pathlib.Path`.

    The only function in this module that touches the filesystem; it exists so
    the CLI and the diagnostic tools do not each re-implement it.
    """
    target = Path(path)
    if target.parent and not target.parent.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(render_chart(bars, symbol=symbol, timeframe=timeframe, **kwargs))
    return target
