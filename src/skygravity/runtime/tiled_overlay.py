"""Tiled window geometry and normalized-to-screen coordinate mapping for transparent overlays."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

VALID_TILE_REGIONS: tuple[str, ...] = ("right_half", "left_half", "right_two_thirds", "full")


@dataclass(frozen=True, slots=True)
class ScreenRect:
    """Screen rectangle in top-left-origin logical points."""

    x: float
    y: float
    w: float
    h: float

    def to_dict(self) -> dict[str, float]:
        return {
            "x": round(float(self.x), 2),
            "y": round(float(self.y), 2),
            "w": round(max(1.0, float(self.w)), 2),
            "h": round(max(1.0, float(self.h)), 2),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> ScreenRect:
        return cls(
            x=float(raw["x"]),
            y=float(raw["y"]),
            w=max(1.0, float(raw["w"])),
            h=max(1.0, float(raw["h"])),
        )


@dataclass(frozen=True, slots=True)
class SlotWindowBinding:
    """Binds a SkyGravity logical slot (1..6) to a real tiled OS window rect."""

    slot_id: int
    rect: ScreenRect
    content_inset_top: float = 0.0
    window_id: int | None = None
    pid: int | None = None
    app_name: str = ""
    title: str = ""

    def content_rect(self) -> ScreenRect:
        inset = max(0.0, min(self.rect.h - 1.0, float(self.content_inset_top)))
        return ScreenRect(
            x=self.rect.x,
            y=self.rect.y + inset,
            w=self.rect.w,
            h=max(1.0, self.rect.h - inset),
        )

    def map_cursor(self, nx: float, ny: float) -> dict[str, float]:
        cx = max(0.0, min(1.0, float(nx)))
        cy = max(0.0, min(1.0, float(ny)))
        c = self.content_rect()
        return {
            "x": round(c.x + c.w * cx, 2),
            "y": round(c.y + c.h * cy, 2),
        }

    def map_highlight(self, hl: Mapping[str, Any] | None) -> dict[str, float] | None:
        if not hl:
            return None
        try:
            nx = max(0.0, min(1.0, float(hl["x"])))
            ny = max(0.0, min(1.0, float(hl["y"])))
            nw = max(0.0, min(1.0, float(hl["w"])))
            nh = max(0.0, min(1.0, float(hl["h"])))
        except (KeyError, TypeError, ValueError):
            return None
        c = self.content_rect()
        return {
            "x": round(c.x + c.w * nx, 2),
            "y": round(c.y + c.h * ny, 2),
            "w": round(max(1.0, c.w * nw), 2),
            "h": round(max(1.0, c.h * nh), 2),
        }

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "x": round(float(self.rect.x), 2),
            "y": round(float(self.rect.y), 2),
            "w": round(max(1.0, float(self.rect.w)), 2),
            "h": round(max(1.0, float(self.rect.h)), 2),
            "content_inset_top": round(max(0.0, float(self.content_inset_top)), 2),
        }
        if self.window_id is not None:
            out["window_id"] = int(self.window_id)
        if self.pid is not None:
            out["pid"] = int(self.pid)
        if self.app_name:
            out["app_name"] = self.app_name
        if self.title:
            out["title"] = self.title
        return out


def resolve_region_rect(display: ScreenRect, region: str = "right_half") -> ScreenRect:
    """Resolve a named screen region into a logical ScreenRect."""
    reg = (region or "right_half").strip().lower()
    if reg == "full":
        return display
    if reg == "left_half":
        return ScreenRect(display.x, display.y, display.w * 0.5, display.h)
    if reg == "right_two_thirds":
        w = display.w * (2.0 / 3.0)
        return ScreenRect(display.x + (display.w - w), display.y, w, display.h)
    # Default: right_half
    half_w = display.w * 0.5
    return ScreenRect(display.x + half_w, display.y, half_w, display.h)


def compute_tile_rects(
    display: ScreenRect,
    *,
    count: int = 6,
    region: str = "right_half",
    layout: str = "auto",
    gap: float = 8.0,
    padding: float = 8.0,
) -> dict[int, ScreenRect]:
    """Compute deterministic tiled window rectangles matching the Swift overlay app."""
    clamped_count = max(1, min(6, int(count)))
    area = resolve_region_rect(display, region=region)
    aspect = area.w / max(1.0, area.h)
    lay = (layout or "auto").strip().lower()

    if lay == "2x3":
        cols, rows = 2, 3
    elif lay == "3x2":
        cols, rows = 3, 2
    elif lay == "2x2":
        cols, rows = 2, 2
    else:
        if clamped_count == 1:
            cols, rows = 1, 1
        elif clamped_count == 2:
            cols, rows = (1, 2) if aspect <= 1.2 else (2, 1)
        elif clamped_count == 3:
            cols, rows = (1, 3) if aspect <= 1.2 else (3, 1)
        elif clamped_count == 4:
            cols, rows = 2, 2
        else:
            cols, rows = (2, 3) if aspect <= 1.2 else (3, 2)

    pad = max(0.0, float(padding))
    g = max(0.0, float(gap))
    usable_w = max(float(cols), area.w - pad * 2.0 - g * (cols - 1))
    usable_h = max(float(rows), area.h - pad * 2.0 - g * (rows - 1))
    cell_w = usable_w / cols
    cell_h = usable_h / rows

    total = min(clamped_count, cols * rows)
    out: dict[int, ScreenRect] = {}
    for idx in range(total):
        col = idx % cols
        row = idx // cols
        out[idx + 1] = ScreenRect(
            x=round(area.x + pad + col * (cell_w + g), 2),
            y=round(area.y + pad + row * (cell_h + g), 2),
            w=round(cell_w, 2),
            h=round(cell_h, 2),
        )
    return out


__all__ = [
    "ScreenRect",
    "SlotWindowBinding",
    "VALID_TILE_REGIONS",
    "compute_tile_rects",
    "resolve_region_rect",
]
