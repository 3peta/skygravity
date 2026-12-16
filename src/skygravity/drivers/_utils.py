"""Shared internal helpers for SkyGravity OS drivers (dHash, JPEG encoding, privacy masking)."""

from __future__ import annotations

import io
from typing import Sequence

from PIL import Image, ImageDraw

from skygravity.core.contracts import BBoxPx, clean_ui_text


def compute_dhash(image: Image.Image) -> int:
    """Compute a 64-bit perceptual difference hash (9x8 grayscale horizontal gradient)."""
    gray = image.convert("L").resize((9, 8), Image.Resampling.BILINEAR)
    get_data = getattr(gray, "get_flattened_data", gray.getdata)
    pixels = list(get_data())
    bits = 0
    bit_idx = 0
    for row in range(8):
        row_start = row * 9
        for col in range(8):
            if pixels[row_start + col] > pixels[row_start + col + 1]:
                bits |= 1 << bit_idx
            bit_idx += 1
    return bits


def encode_jpeg(image: Image.Image, quality: int = 80) -> bytes:
    """Encode a PIL Image as RGB JPEG bytes."""
    rgb = image.convert("RGB") if image.mode != "RGB" else image
    buf = io.BytesIO()
    rgb.save(buf, format="JPEG", quality=quality)
    return buf.getvalue()


def matches_excluded_app(
    candidates: Sequence[str],
    exclude_apps: Sequence[str],
) -> bool:
    """Return True if any candidate string contains any exclude_apps pattern (case-insensitive)."""
    if not exclude_apps:
        return False
    needles = [clean_ui_text(p).lower() for p in exclude_apps if clean_ui_text(p)]
    if not needles:
        return False
    haystacks = [clean_ui_text(c).lower() for c in candidates if c]
    return any(needle in hay for hay in haystacks for needle in needles)


def mask_excluded_rects(
    image: Image.Image,
    excluded_rects: Sequence[BBoxPx],
    crop_region: BBoxPx | None = None,
) -> Image.Image:
    """Black out excluded window rectangles for privacy before frame emission."""
    if not excluded_rects:
        return image
    ox = crop_region.x if crop_region is not None else 0
    oy = crop_region.y if crop_region is not None else 0
    out = image.copy()
    draw = ImageDraw.Draw(out)
    for rect in excluded_rects:
        if rect.w <= 0 or rect.h <= 0:
            continue
        x0 = max(0, rect.x - ox)
        y0 = max(0, rect.y - oy)
        x1 = min(out.width, rect.x + rect.w - ox)
        y1 = min(out.height, rect.y + rect.h - oy)
        if x1 > x0 and y1 > y0:
            draw.rectangle([x0, y0, x1 - 1, y1 - 1], fill=(0, 0, 0))
    return out
