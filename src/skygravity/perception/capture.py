"""Visual perception helpers: perceptual dHash, pixel diff bounding boxes, ROI cropping, and frame buffer."""

from __future__ import annotations

import hashlib
import io
import math
from collections import deque

from PIL import Image, ImageChops, UnidentifiedImageError

from skygravity.core.contracts import BBoxPx, Frame


def _fallback_hash64(data: bytes) -> int:
    if not data:
        return 0
    digest = hashlib.blake2b(data, digest_size=8).digest()
    return int.from_bytes(digest, "big")


def compute_dhash(jpeg_bytes: bytes) -> int:
    """Compute a 64-bit perceptual difference hash (9x8 grayscale horizontal gradient)."""
    if not jpeg_bytes:
        return 0
    try:
        with Image.open(io.BytesIO(jpeg_bytes)) as img:
            gray = img.convert("L").resize((9, 8), Image.Resampling.BILINEAR)
            if hasattr(gray, "get_flattened_data"):
                pixels = list(gray.get_flattened_data())
            else:
                pixels = list(gray.getdata())
    except (UnidentifiedImageError, OSError, ValueError):
        return _fallback_hash64(jpeg_bytes)

    value = 0
    bit_idx = 0
    for y in range(8):
        row_offset = y * 9
        for x in range(8):
            if pixels[row_offset + x] > pixels[row_offset + x + 1]:
                value |= 1 << bit_idx
            bit_idx += 1
    return value


def hamming_distance(a: int, b: int) -> int:
    """Return Hamming distance between two 64-bit integer hashes."""
    return (int(a) ^ int(b)).bit_count()


def compute_diff_box(
    prev_jpeg: bytes | None,
    cur_jpeg: bytes,
    threshold: int = 22,
) -> tuple[float, BBoxPx | None]:
    """Compute changed area fraction and full-resolution bounding box between two JPEG frames."""
    if prev_jpeg is None or not prev_jpeg:
        return (1.0, None)
    if prev_jpeg == cur_jpeg:
        return (0.0, None)

    try:
        with (
            Image.open(io.BytesIO(prev_jpeg)) as prev_img,
            Image.open(io.BytesIO(cur_jpeg)) as cur_img,
        ):
            full_w, full_h = cur_img.size
            if full_w <= 0 or full_h <= 0:
                return (0.0, None)

            if prev_img.size != cur_img.size:
                prev_aligned = prev_img.resize((full_w, full_h), Image.Resampling.BILINEAR)
            else:
                prev_aligned = prev_img

            small_w = max(1, min(160, full_w))
            small_h = max(1, round(full_h * (small_w / full_w)))

            prev_small = prev_aligned.convert("L").resize((small_w, small_h), Image.Resampling.BILINEAR)
            cur_small = cur_img.convert("L").resize((small_w, small_h), Image.Resampling.BILINEAR)

            diff = ImageChops.difference(prev_small, cur_small)
            mask = diff.point(lambda p: 255 if p > threshold else 0)
            bbox = mask.getbbox()
            if bbox is None:
                return (0.0, None)

            changed_pixels = mask.histogram()[255]
            fraction = changed_pixels / float(small_w * small_h)

            scale_x = full_w / float(small_w)
            scale_y = full_h / float(small_h)
            x0 = max(0, int(math.floor(bbox[0] * scale_x)))
            y0 = max(0, int(math.floor(bbox[1] * scale_y)))
            x1 = min(full_w, int(math.ceil(bbox[2] * scale_x)))
            y1 = min(full_h, int(math.ceil(bbox[3] * scale_y)))
            return (fraction, BBoxPx(x0, y0, max(1, x1 - x0), max(1, y1 - y0)))
    except (UnidentifiedImageError, OSError, ValueError):
        return (1.0, None)


def crop_frame(
    frame: Frame,
    box: BBoxPx,
    pad: int = 24,
    quality: int = 78,
) -> Frame:
    """Crop a Frame's JPEG image around `box` with padding and set `crop_box`."""
    with Image.open(io.BytesIO(frame.jpeg_bytes)) as img:
        img_w, img_h = img.size
        x0 = max(0, min(img_w - 1, box.x - pad))
        y0 = max(0, min(img_h - 1, box.y - pad))
        x1 = min(img_w, max(x0 + 1, box.x + max(1, box.w) + pad))
        y1 = min(img_h, max(y0 + 1, box.y + max(1, box.h) + pad))

        cropped = img.crop((x0, y0, x1, y1))
        buf = io.BytesIO()
        cropped.convert("RGB").save(buf, format="JPEG", quality=quality)
        out_bytes = buf.getvalue()

    return Frame(
        jpeg_bytes=out_bytes,
        width=cropped.width,
        height=cropped.height,
        timestamp=frame.timestamp,
        seq=frame.seq,
        dhash=compute_dhash(out_bytes),
        crop_box=BBoxPx(x0, y0, cropped.width, cropped.height),
        mime_type="image/jpeg",
    )


class FrameRingBuffer:
    """Bounded ring buffer storing recent Frames with automatic dHash and diff-box tracking."""

    def __init__(self, capacity: int = 16) -> None:
        self.capacity = max(1, int(capacity))
        self._frames: deque[Frame] = deque(maxlen=self.capacity)

    def push(self, frame: Frame) -> tuple[Frame, float, BBoxPx | None]:
        if frame.dhash == 0:
            frame.dhash = compute_dhash(frame.jpeg_bytes)
        prev = self.newest()
        prev_bytes = prev.jpeg_bytes if prev is not None else None
        changed_fraction, diff_box = compute_diff_box(prev_bytes, frame.jpeg_bytes)
        self._frames.append(frame)
        return (frame, changed_fraction, diff_box)

    def newest(self) -> Frame | None:
        return self._frames[-1] if self._frames else None

    def __len__(self) -> int:
        return len(self._frames)
