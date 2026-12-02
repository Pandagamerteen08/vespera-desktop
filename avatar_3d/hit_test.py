"""Pixel-accurate click-through and petting hit-testing.

Two layers work together on Windows:

1. The OS window is layered with per-pixel alpha so transparent pixels pass
   clicks through natively.
2. This module answers "what did he just touch?" for the interactive parts,
   because a character's silhouette is more than its alpha mask: hair should
   not open the menu, her head should accept a pat, and the menu button is a
   small explicit hotspot.

The mask is produced by the renderer (read-back of the alpha channel, downscaled)
and shipped to Python with the ``avatar.hitmask`` message.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class HitRegion(StrEnum):
    NONE = "none"
    HEAD = "head"
    BODY = "body"
    MENU = "menu"


@dataclass(frozen=True, slots=True)
class Hotspot:
    """A rectangle in overlay pixel space with a semantic region."""

    region: HitRegion
    x: int
    y: int
    width: int
    height: int

    def contains(self, x: float, y: float) -> bool:
        return self.x <= x < self.x + self.width and self.y <= y < self.y + self.height

    def as_dict(self) -> dict[str, object]:
        return {
            "region": str(self.region),
            "x": self.x,
            "y": self.y,
            "width": self.width,
            "height": self.height,
        }


@dataclass(frozen=True, slots=True)
class AlphaMask:
    """Row-major alpha coverage, one byte per pixel (0 = fully transparent)."""

    width: int
    height: int
    data: bytes

    def __post_init__(self) -> None:
        if self.width <= 0 or self.height <= 0:
            raise ValueError("mask dimensions must be positive")
        if len(self.data) != self.width * self.height:
            raise ValueError(
                f"mask data has {len(self.data)} bytes, expected {self.width * self.height}"
            )

    @classmethod
    def from_rows(cls, rows: list[list[int]]) -> AlphaMask:
        if not rows or not rows[0]:
            raise ValueError("rows must be a non-empty 2D list")
        width = len(rows[0])
        if any(len(row) != width for row in rows):
            raise ValueError("all mask rows must have equal length")
        data = bytes(max(0, min(255, int(value))) for row in rows for value in row)
        return cls(width=width, height=len(rows), data=data)

    @classmethod
    def from_rects(
        cls, width: int, height: int, rects: list[tuple[int, int, int, int]], alpha: int = 255
    ) -> AlphaMask:
        buffer = bytearray(width * height)
        for x, y, w, h in rects:
            for row in range(max(0, y), min(height, y + h)):
                start = row * width + max(0, x)
                end = row * width + min(width, x + w)
                for index in range(start, end):
                    buffer[index] = alpha
        return cls(width=width, height=height, data=bytes(buffer))

    def alpha_at(self, x: int, y: int) -> int:
        if not (0 <= x < self.width and 0 <= y < self.height):
            return 0
        return self.data[y * self.width + x]

    def coverage(self, rect: Hotspot) -> float:
        total = rect.width * rect.height
        if total <= 0:
            return 0.0
        filled = 0
        for y in range(rect.y, min(self.height, rect.y + rect.height)):
            for x in range(rect.x, min(self.width, rect.x + rect.width)):
                if self.alpha_at(x, y) > 0:
                    filled += 1
        return round(filled / total, 4)


@dataclass(frozen=True, slots=True)
class HitTestResult:
    region: HitRegion
    x: int
    y: int
    alpha: int
    pass_through: bool

    def as_dict(self) -> dict[str, object]:
        return {
            "region": str(self.region),
            "x": self.x,
            "y": self.y,
            "alpha": self.alpha,
            "pass_through": self.pass_through,
        }


class HitTester:
    """Maps screen coordinates to regions using the alpha mask and hotspots."""

    def __init__(
        self,
        mask: AlphaMask,
        *,
        hotspots: list[Hotspot] | None = None,
        alpha_threshold: int = 8,
        prefer_hotspots: bool = True,
    ) -> None:
        if not 0 <= alpha_threshold <= 255:
            raise ValueError("alpha_threshold must be within 0..255")
        self.mask = mask
        self.hotspots = list(hotspots or [])
        self.alpha_threshold = alpha_threshold
        self.prefer_hotspots = prefer_hotspots

    def _inside(self, x: int, y: int) -> bool:
        return 0 <= x < self.mask.width and 0 <= y < self.mask.height

    def test(self, x: int, y: int) -> HitTestResult:
        if not self._inside(x, y):
            return HitTestResult(HitRegion.NONE, x, y, 0, True)

        alpha = self.mask.alpha_at(x, y)
        opaque = alpha >= self.alpha_threshold

        if self.prefer_hotspots:
            for hotspot in self.hotspots:
                if not hotspot.contains(x, y) or hotspot.region is HitRegion.NONE:
                    continue
                # The menu cog is a UI target and always captures, even over a
                # transparent pixel. Character hotspots only classify opaque
                # pixels so the desktop stays clickable through her silhouette
                # gaps (hair strands, skirt edges, anti-aliased borders).
                if hotspot.region is HitRegion.MENU or opaque:
                    return HitTestResult(hotspot.region, x, y, alpha, False)

        if not opaque:
            return HitTestResult(HitRegion.NONE, x, y, alpha, True)
        return HitTestResult(HitRegion.BODY, x, y, alpha, False)

    def should_pass_through(self, x: int, y: int) -> bool:
        return self.test(x, y).pass_through


def scale_to_mask(
    x: float,
    y: float,
    *,
    screen_width: int,
    screen_height: int,
    mask_width: int,
    mask_height: int,
) -> tuple[int, int]:
    """Map a click in screen space into mask space (handles render scale)."""

    if screen_width <= 0 or screen_height <= 0:
        raise ValueError("screen dimensions must be positive")
    mx = int(x * mask_width / screen_width)
    my = int(y * mask_height / screen_height)
    return max(0, min(mask_width - 1, mx)), max(0, min(mask_height - 1, my))


def default_hotspots(width: int, height: int) -> list[Hotspot]:
    """Reasonable default regions for a 1080p overlay: head, body, menu cog."""

    return [
        Hotspot(HitRegion.MENU, width - 72, 24, 48, 48),
        Hotspot(HitRegion.HEAD, int(width * 0.38), int(height * 0.06), int(width * 0.24), int(height * 0.22)),
        Hotspot(HitRegion.BODY, int(width * 0.30), int(height * 0.28), int(width * 0.40), int(height * 0.62)),
    ]
