"""Tighten a model-reported item box against the mat.

The vision model says roughly where each item is; its boxes are often shifted enough to
clip the item. On a plain coloured mat the item's real outline is easy to see, so each box
is snapped to it: grown until its edges sit on mat, then shrunk onto the item.

Station shots use their own segmentation (segment.py); this is the path for phone photos. It only acts
when the photo is mostly one saturated colour; any other photo keeps the model's box.
"""

from __future__ import annotations

import io

import numpy as np
from PIL import Image, ImageOps, UnidentifiedImageError

WORK_EDGE = 600        # the mask is computed on a copy this long
MAT_MIN_SHARE = 0.4    # below this share of mat pixels, the photo is not a mat shot
HUE_WINDOW = 20        # how far (of 255) a pixel's hue may sit from the mat's and still be mat
MAT_MIN_SAT = 70       # paler than this is not mat (white, silver, grey items)
MAT_MIN_VALUE = 35     # darker than this is not mat (black items)
MAX_GROWTH = 0.35      # an edge may move out by at most this share of the photo


def item_mask(img: Image.Image) -> np.ndarray | None:
    """True where a pixel is not mat, or None if the photo isn't mostly one mat colour."""
    hsv = np.asarray(img.convert("HSV"), dtype=np.int16)
    h, s, v = hsv[..., 0], hsv[..., 1], hsv[..., 2]
    coloured = (s >= MAT_MIN_SAT) & (v >= MAT_MIN_VALUE)
    if coloured.mean() < MAT_MIN_SHARE:
        return None
    mat_hue = int(np.bincount(h[coloured], minlength=256).argmax())
    away = np.abs(h - mat_hue)
    away = np.minimum(away, 256 - away)        # hue wraps around
    mat = coloured & (away <= HUE_WINDOW)
    if mat.mean() < MAT_MIN_SHARE:
        return None
    return ~mat


def snap(mask: np.ndarray, box: tuple[int, int, int, int]) -> tuple[int, int, int, int] | None:
    """Move the edges of box (x0, y0, x1, y1; x1 and y1 exclusive) onto the item under it."""
    height, width = mask.shape
    x0, y0, x1, y1 = box
    if not mask[y0:y1, x0:x1].any():
        return None
    grow_x, grow_y = int(MAX_GROWTH * width), int(MAX_GROWTH * height)
    limits = (max(0, x0 - grow_x), max(0, y0 - grow_y),
              min(width, x1 + grow_x), min(height, y1 + grow_y))
    # A stray pixel or two is noise, not the item continuing past the edge.
    touching = lambda line: int(line.sum()) >= 2
    moved = True
    while moved:                               # out, until every edge sits on mat
        moved = False
        if x0 > limits[0] and touching(mask[y0:y1, x0 - 1]):
            x0, moved = x0 - 1, True
        if x1 < limits[2] and touching(mask[y0:y1, x1]):
            x1, moved = x1 + 1, True
        if y0 > limits[1] and touching(mask[y0 - 1, x0:x1]):
            y0, moved = y0 - 1, True
        if y1 < limits[3] and touching(mask[y1, x0:x1]):
            y1, moved = y1 + 1, True
    while x1 - x0 > 1 and not touching(mask[y0:y1, x0]):       # in, onto the item
        x0 += 1
    while x1 - x0 > 1 and not touching(mask[y0:y1, x1 - 1]):
        x1 -= 1
    while y1 - y0 > 1 and not touching(mask[y0, x0:x1]):
        y0 += 1
    while y1 - y0 > 1 and not touching(mask[y1 - 1, x0:x1]):
        y1 -= 1
    return x0, y0, x1, y1


def refine(photo: bytes, boxes: list[list[float]]) -> list[list[float]]:
    """Each box ([left, top, right, bottom] as fractions) snapped to its item where the
    photo allows it; otherwise returned as it came."""
    try:
        img = ImageOps.exif_transpose(Image.open(io.BytesIO(photo))).convert("RGB")
    except (UnidentifiedImageError, OSError):
        return boxes
    img.thumbnail((WORK_EDGE, WORK_EDGE))
    mask = item_mask(img)
    if mask is None:
        return boxes
    height, width = mask.shape
    out = []
    for box in boxes:
        px = (int(box[0] * width), int(box[1] * height),
              max(int(box[0] * width) + 1, round(box[2] * width)),
              max(int(box[1] * height) + 1, round(box[3] * height)))
        snapped = snap(mask, px)
        if snapped is None or (snapped[2] - snapped[0]) < 3 or (snapped[3] - snapped[1]) < 3:
            out.append(box)
            continue
        x0, y0, x1, y1 = snapped
        out.append([round(x0 / width, 4), round(y0 / height, 4),
                    round(x1 / width, 4), round(y1 / height, 4)])
    return out
