"""Find the items in an overhead shot from the photo station.

The mat carries four ArUco markers whose positions are recorded in a layout file (in mm).
From any two or more of them the shot is straightened to a top-down view at a known scale,
the mat is separated from what lies on it, and each item comes back as a numbered region:
its box in the original photo and its size in mm.

Ported from the detect_items.py prototype. Phone photos never come through here.
"""

from __future__ import annotations

import io
import json
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageOps, UnidentifiedImageError

DICTIONARY = cv2.aruco.DICT_6X6_250
PPMM = 3.0             # working scale of the top-down view, pixels per mm
PAD_MM = 0.0           # nothing outside the markers is looked at: the table edge shows there
MAT_CHROMA = 14.0      # how far a pixel's colour (Lab a, b) may sit from the mat's and still be mat
THRESH = 18.0          # colour distance from the mat that counts as an item
MIN_AREA_MM2 = 60.0    # smaller than this is a speck of debris
EDGE_SLIVER_MM = 12.0  # a strip thinner than this along the working area's edge is ignored
MAX_REGIONS = 60       # more than this is a dirty mat, not a box of tools
DEFAULT_LAYOUT = Path(__file__).with_name("station_layout.json")


@dataclass
class Region:
    number: int                 # as drawn on the annotated photo, from 1
    box: list[float]            # [left, top, right, bottom] as fractions of the original photo
    length_mm: float
    width_mm: float
    outline: np.ndarray | None = None   # the outline's points, same fractions; None: use the box

    GRID = 500                  # outlines are compared with boxes on a grid this many cells wide

    def _mask(self) -> np.ndarray:
        mask = np.zeros((self.GRID, self.GRID), np.uint8)
        if self.outline is None:
            x0, y0, x1, y1 = (int(round(v * self.GRID)) for v in self.box)
            mask[y0:y1, x0:x1] = 1
        else:
            cv2.fillPoly(mask, [np.round(self.outline * self.GRID).astype(np.int32)], 1)
        return mask

    def inside(self, box: list[float]) -> float:
        """How much of `box` this outline fills, 0 to 1."""
        x0, y0, x1, y1 = (int(round(min(max(v, 0.0), 1.0) * self.GRID)) for v in box)
        if x1 <= x0 or y1 <= y0:
            return 0.0
        return float(self._mask()[y0:y1, x0:x1].mean())

    def trim(self, box: list[float], slack: float = 0.015) -> list[float] | None:
        """`box` pulled in to the part of this outline it holds. A side that stopped up to
        `slack` short of the outline's edge is let out to it; a side that cuts through the
        outline (where the next thing begins) stays where it is."""
        cell = lambda v: int(round(min(max(v, 0.0), 1.0) * self.GRID))
        tight = [cell(v) for v in box]
        loose = [cell(box[0] - slack), cell(box[1] - slack), cell(box[2] + slack), cell(box[3] + slack)]
        ys, xs = np.nonzero(self._mask()[loose[1]:loose[3], loose[0]:loose[2]])
        if len(xs) == 0:
            return None
        cut = [loose[0] + int(xs.min()), loose[1] + int(ys.min()),
               loose[0] + int(xs.max()) + 1, loose[1] + int(ys.max()) + 1]
        for side in range(4):
            if cut[side] == loose[side]:        # the outline runs on past the slack: no edge here
                cut[side] = max(cut[side], tight[side]) if side < 2 else min(cut[side], tight[side])
        if cut[2] - cut[0] < 0.01 * self.GRID or cut[3] - cut[1] < 0.01 * self.GRID:
            return None
        return [round(v / self.GRID, 4) for v in cut]


@dataclass
class Segmentation:
    regions: list[Region]
    annotated: bytes            # the photo, downsized, with each region outlined and numbered
    markers_used: int


def load_layout(path: Path | None = None) -> dict | None:
    """The station's marker layout, or None if there isn't a usable one."""
    try:
        layout = json.loads((path or DEFAULT_LAYOUT).read_text())
        return layout if layout.get("markers") and layout.get("rect_mm") else None
    except (OSError, ValueError):
        return None


def markers_seen(photo: bytes, layout: dict) -> tuple[int, int]:
    """How many of the layout's markers a shot shows, and how many there are."""
    total = len(layout["markers"])
    return total - len(markers_missing(photo, layout)), total


def markers_missing(photo: bytes, layout: dict) -> list[str]:
    """The corners of the mat whose marker a shot doesn't show: "top left", "bottom right"."""
    try:
        pil = ImageOps.exif_transpose(Image.open(io.BytesIO(photo))).convert("L")
    except (UnidentifiedImageError, OSError):
        found = {}
    else:
        found = find_markers(np.asarray(pil))
    width, height = layout["rect_mm"]
    missing = []
    for key, pts in layout["markers"].items():
        if int(key) not in found:
            x, y = np.array(pts).mean(axis=0)
            missing.append((y > height / 2, x > width / 2))
    return [f"{'bottom' if low else 'top'} {'right' if right else 'left'}"
            for low, right in sorted(missing)]


def find_markers(gray: np.ndarray) -> dict[int, np.ndarray]:
    """Marker id -> its four corners in the photo."""
    dictionary = cv2.aruco.getPredefinedDictionary(DICTIONARY)
    tuned = cv2.aruco.DetectorParameters()
    tuned.adaptiveThreshWinSizeMax = 63
    tuned.adaptiveThreshWinSizeStep = 6
    tuned.polygonalApproxAccuracyRate = 0.05
    tuned.cornerRefinementMethod = cv2.aruco.CORNER_REFINE_SUBPIX
    found: dict[int, np.ndarray] = {}
    # The tuned settings place corners best; the defaults pick up a marker the tuned ones
    # miss near a soft corner of the frame.
    for params in (tuned, cv2.aruco.DetectorParameters()):
        corners, ids, _ = cv2.aruco.ArucoDetector(dictionary, params).detectMarkers(gray)
        if ids is not None:
            for c, i in zip(corners, ids.flatten()):
                found.setdefault(int(i), c.reshape(4, 2))
    return found


def _mat_colour(pixels: np.ndarray) -> np.ndarray:
    """The mat's Lab colour: the most common saturated colour in the view.

    Not the median: once white, black and grey items cover about half the mat, the median
    of each channel lands between mat and items, on a colour nothing in the shot has, and
    then the whole mat reads as an item.
    """
    ab = pixels[:, 1:]
    coloured = np.linalg.norm(ab - 128, axis=1) > 20       # the mat is not grey
    pool = pixels[coloured] if coloured.mean() > 0.05 else pixels
    hist, a_edges, b_edges = np.histogram2d(pool[:, 1], pool[:, 2], bins=64, range=[[0, 256]] * 2)
    ia, ib = np.unravel_index(hist.argmax(), hist.shape)
    peak = np.array([(a_edges[ia] + a_edges[ia + 1]) / 2, (b_edges[ib] + b_edges[ib + 1]) / 2])
    near = pool[np.linalg.norm(pool[:, 1:] - peak, axis=1) < 8]
    return np.median(near if len(near) else pool, axis=0)


def _mat_mask(top: np.ndarray, valid: np.ndarray) -> np.ndarray:
    """255 where the top-down view shows something that isn't mat."""
    lab = cv2.cvtColor(cv2.GaussianBlur(top, (5, 5), 0), cv2.COLOR_BGR2LAB).astype(np.float32)
    mat = _mat_colour(lab[valid > 0].reshape(-1, 3))
    lab[valid == 0] = mat                      # outside the photo counts as mat
    ref = np.ones_like(lab) * mat
    # Mat brightness is taken locally (averaged over about 200 mm), so uneven light across
    # the mat doesn't read as one large item. Only mat-coloured pixels go into that average:
    # with everything included, a couple of large white packages raised the "mat" level
    # around them until the whole mat read as darker than itself, i.e. as one item.
    matlike = ((np.linalg.norm(lab[..., 1:] - mat[1:], axis=2) < MAT_CHROMA)
               & (valid > 0)).astype(np.float32)
    shrink = dict(fx=0.125, fy=0.125, interpolation=cv2.INTER_AREA)
    level = cv2.resize(lab[..., 0] * matlike, None, **shrink)
    share = cv2.resize(matlike, None, **shrink)
    k = min(255, max(3, int(200 * PPMM / 8) | 1))
    level, share = cv2.blur(level, (k, k)), cv2.blur(share, (k, k))
    bg = np.where(share > 0.05, level / np.maximum(share, 1e-6), mat[0]).astype(np.float32)
    bg = cv2.GaussianBlur(bg, (0, 0), k / 4)
    ref[..., 0] = cv2.resize(bg, (lab.shape[1], lab.shape[0]), interpolation=cv2.INTER_LINEAR)
    diff = lab - ref
    diff[..., 0] = np.minimum(diff[..., 0] * 0.5, 0)   # shadows count half, glare not at all
    mask = (np.linalg.norm(diff, axis=2) > THRESH).astype(np.uint8) * 255
    mask[valid == 0] = 0
    return mask


def segment(photo: bytes, layout: dict, max_edge: int = 2000) -> Segmentation | None:
    """The items in a station shot, or None when fewer than two known markers are visible
    (a phone photo, a covered mat, a moved camera): the caller then treats it as any photo."""
    try:
        pil = ImageOps.exif_transpose(Image.open(io.BytesIO(photo))).convert("RGB")
    except (UnidentifiedImageError, OSError):
        return None
    img = cv2.cvtColor(np.asarray(pil), cv2.COLOR_RGB2BGR)
    height, width = img.shape[:2]

    found = find_markers(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY))
    src, dst = [], []
    for key, pts in layout["markers"].items():
        if int(key) in found:
            src.extend(found[int(key)])
            dst.extend(pts)
    used = len(src) // 4
    if used < 2:
        return None
    pad = PAD_MM * PPMM
    dst_px = np.array(dst, np.float32) * PPMM + pad
    H, _ = cv2.findHomography(np.array(src, np.float32), dst_px, cv2.RANSAC, 3.0)
    if H is None:
        return None
    rect_w, rect_h = layout["rect_mm"]
    size = (int(rect_w * PPMM + 2 * pad), int(rect_h * PPMM + 2 * pad))
    top = cv2.warpPerspective(img, H, size)
    valid = cv2.warpPerspective(np.full((height, width), 255, np.uint8), H, size)
    valid = cv2.erode(valid, np.ones((9, 9), np.uint8))    # the photo's own edge is not an item

    mask = _mat_mask(top, valid)
    for pts in layout["markers"].values():                  # the markers are not items
        cx, cy = np.array(pts).mean(axis=0) * PPMM + pad
        side = np.linalg.norm(np.array(pts[0]) - np.array(pts[1])) * PPMM
        cv2.rectangle(mask, (int(cx - side), int(cy - side)), (int(cx + side), int(cy + side)), 0, -1)
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, kernel)
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel, iterations=2)

    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    contours = [c for c in contours if cv2.contourArea(c) >= MIN_AREA_MM2 * PPMM ** 2
                and not _edge_sliver(c, size)]
    contours = sorted(contours, key=cv2.contourArea, reverse=True)[:MAX_REGIONS]

    def reading_order(c):                                   # rows of about 80 mm, left to right
        x, y, w, h = cv2.boundingRect(c)
        return (int((y + h / 2) / (80 * PPMM)), x)

    back = np.linalg.inv(H)
    shrink = min(1.0, max_edge / max(width, height))
    canvas = cv2.resize(img, None, fx=shrink, fy=shrink, interpolation=cv2.INTER_AREA)
    regions = []
    for number, c in enumerate(sorted(contours, key=reading_order), start=1):
        (_, _), (rw, rh), _ = cv2.minAreaRect(c)
        length, breadth = sorted((rw / PPMM, rh / PPMM), reverse=True)
        outline = cv2.perspectiveTransform(c.astype(np.float32), back).reshape(-1, 2)
        x0, y0 = np.clip(outline.min(axis=0), 0, (width, height))
        x1, y1 = np.clip(outline.max(axis=0), 0, (width, height))
        if x1 - x0 < 2 or y1 - y0 < 2:
            continue
        regions.append(Region(number=number,
                              box=[round(float(x0 / width), 4), round(float(y0 / height), 4),
                                   round(float(x1 / width), 4), round(float(y1 / height), 4)],
                              length_mm=round(float(length), 1), width_mm=round(float(breadth), 1),
                              outline=outline / (width, height)))
        _draw(canvas, (outline * shrink).astype(np.int32), number)
    ok, encoded = cv2.imencode(".jpg", canvas, [cv2.IMWRITE_JPEG_QUALITY, 88])
    if not ok:
        return None
    return Segmentation(regions=regions, annotated=encoded.tobytes(), markers_used=used)


def _edge_sliver(contour: np.ndarray, size: tuple[int, int]) -> bool:
    """A thin strip along the edge of the working area: the table or mat edge, not an item."""
    x, y, w, h = cv2.boundingRect(contour)
    on_edge = x <= 2 or y <= 2 or x + w >= size[0] - 2 or y + h >= size[1] - 2
    return on_edge and min(cv2.minAreaRect(contour)[1]) < EDGE_SLIVER_MM * PPMM


def _draw(canvas: np.ndarray, outline: np.ndarray, number: int) -> None:
    """Outline one region in red and put its number beside it, on a solid tag."""
    cv2.polylines(canvas, [outline.reshape(-1, 1, 2)], True, (0, 0, 255), 3, cv2.LINE_AA)
    text = str(number)
    scale = max(0.9, canvas.shape[1] / 1600)
    thick = max(2, round(scale * 2))
    (tw, th), _ = cv2.getTextSize(text, cv2.FONT_HERSHEY_SIMPLEX, scale, thick)
    # The tag sits on the outline's topmost point, so it touches its own item. At the corner
    # of the bounding box it can land on a neighbour (a coil of wire with a long tail).
    top = outline[outline[:, 1].argmin()]
    x = int(np.clip(top[0] - tw // 2 - 5, 0, canvas.shape[1] - tw - 10))
    y = int(np.clip(top[1] - 6, th + 10, canvas.shape[0] - 4))
    cv2.rectangle(canvas, (x, y - th - 8), (x + tw + 10, y + 4), (0, 0, 255), -1)
    cv2.putText(canvas, text, (x + 5, y - 2), cv2.FONT_HERSHEY_SIMPLEX, scale, (255, 255, 255),
                thick, cv2.LINE_AA)
