#!/usr/bin/env python3
"""Quick test of the photo-station pipeline using handheld phone photos.

Finds the 4 corner ArUco markers, warps the photo to a top-down view of the mat
at a known scale, separates items from the mat, and writes one crop per item
plus an overlay and a JSON summary with each item's size in mm.

Usage:
  python3 detect_items.py items.jpg --rect 600 400 [--empty empty.jpg] [--out out/]

--rect W H   Center-to-center distance between the corner markers, in mm
             (W = left-to-right along the top, H = top-to-bottom).
Corner IDs default to 100 (top-left), 101 (top-right), 102 (bottom-right),
103 (bottom-left); change with --ids.
"""
import argparse
import json
import os
import sys

import cv2
import numpy as np

DICT = cv2.aruco.DICT_6X6_250


def find_corners(img, ids_wanted):
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    dictionary = cv2.aruco.getPredefinedDictionary(DICT)
    params = cv2.aruco.DetectorParameters()
    if hasattr(cv2.aruco, "ArucoDetector"):  # OpenCV 4.7+
        corners, ids, _ = cv2.aruco.ArucoDetector(dictionary, params).detectMarkers(gray)
    else:  # older OpenCV
        corners, ids, _ = cv2.aruco.detectMarkers(gray, dictionary, parameters=params)
    found = {}
    if ids is not None:
        for c, i in zip(corners, ids.flatten()):
            found[int(i)] = c.reshape(4, 2)
    missing = [i for i in ids_wanted if i not in found]
    if missing:
        sys.exit(f"Markers not found: {missing} (found: {sorted(found)}). "
                 "Get all four corners in frame, avoid glare on them.")
    centers = np.array([found[i].mean(axis=0) for i in ids_wanted], dtype=np.float32)
    side_px = np.mean([np.linalg.norm(found[i][0] - found[i][1]) for i in ids_wanted])
    return centers, side_px


def detect_all(img):
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    dictionary = cv2.aruco.getPredefinedDictionary(DICT)
    params = cv2.aruco.DetectorParameters()
    params.adaptiveThreshWinSizeMax = 63
    params.adaptiveThreshWinSizeStep = 6
    params.polygonalApproxAccuracyRate = 0.05
    params.cornerRefinementMethod = cv2.aruco.CORNER_REFINE_SUBPIX
    corners, ids, _ = cv2.aruco.ArucoDetector(dictionary, params).detectMarkers(gray)
    return {} if ids is None else {int(i): c.reshape(4, 2) for c, i in zip(corners, ids.flatten())}


def make_layout(img, ids, rect_w, rect_h, path):
    """From a photo showing all 4 markers, record every marker corner in board mm."""
    found = detect_all(img)
    missing = [i for i in ids if i not in found]
    if missing:
        sys.exit(f"Layout photo must show all four markers; missing {missing}")
    src = np.array([found[i].mean(axis=0) for i in ids], np.float32)
    dst = np.array([[0, 0], [rect_w, 0], [rect_w, rect_h], [0, rect_h]], np.float32)
    H = cv2.getPerspectiveTransform(src, dst)
    layout = {"rect_mm": [rect_w, rect_h], "ids": ids, "markers": {}}
    for i in ids:
        pts = cv2.perspectiveTransform(found[i].reshape(-1, 1, 2), H).reshape(4, 2)
        layout["markers"][str(i)] = pts.round(2).tolist()
    with open(path, "w") as f:
        json.dump(layout, f, indent=2)
    print(f"Wrote {path}")


def rectify_layout(img, layout, ppmm, pad_mm):
    """Homography from every visible marker corner; needs 2+ markers."""
    found = detect_all(img)
    src, dst = [], []
    for k, pts in layout["markers"].items():
        if int(k) in found:
            src.extend(found[int(k)])
            dst.extend(pts)
    n = len(src) // 4
    if n < 2:
        sys.exit(f"Only {n} known marker(s) visible; need at least 2.")
    pad = pad_mm * ppmm
    dst = (np.array(dst, np.float32) * ppmm) + pad
    H, _ = cv2.findHomography(np.array(src, np.float32), dst, cv2.RANSAC, 3.0)
    rw, rh = layout["rect_mm"]
    size = (int(rw * ppmm + 2 * pad), int(rh * ppmm + 2 * pad))
    centers = [np.array(p).mean(axis=0) * ppmm + pad for p in layout["markers"].values()]
    print(f"  using {n} of {len(layout['markers'])} markers")
    return cv2.warpPerspective(img, H, size), centers


def rectify(img, ids, rect_w, rect_h, ppmm, pad_mm):
    """Warp so marker centers land on a rectangle of rect_w x rect_h mm."""
    centers, _ = find_corners(img, ids)
    pad = pad_mm * ppmm
    dst = np.array([[pad, pad], [pad + rect_w * ppmm, pad],
                    [pad + rect_w * ppmm, pad + rect_h * ppmm], [pad, pad + rect_h * ppmm]],
                   dtype=np.float32)
    size = (int(rect_w * ppmm + 2 * pad), int(rect_h * ppmm + 2 * pad))
    H = cv2.getPerspectiveTransform(centers, dst)
    return cv2.warpPerspective(img, H, size), dst


def item_mask(top, empty_top, marker_pts, marker_mm, ppmm, thresh):
    blur = cv2.GaussianBlur(top, (5, 5), 0)
    lab = cv2.cvtColor(blur, cv2.COLOR_BGR2LAB).astype(np.float32)
    if empty_top is not None:
        ref = cv2.cvtColor(cv2.GaussianBlur(empty_top, (5, 5), 0), cv2.COLOR_BGR2LAB).astype(np.float32)
    else:
        # No empty-mat shot. Mat colour (a, b) = the most common colour; mat brightness is
        # estimated locally (brightest nearby value, ~200 mm window), so uneven light and
        # shading across the board don't read as items.
        ref = np.ones_like(lab) * np.median(lab.reshape(-1, 3), axis=0)
        small = cv2.resize(lab[..., 0], None, fx=0.125, fy=0.125, interpolation=cv2.INTER_AREA)
        k = max(3, int(200 * ppmm / 8) | 1)
        # Local median brightness (items are a minority of any 200 mm window); masked to
        # mat-coloured, bright pixels so dark tools don't drag it down.
        sm = np.clip(small, 0, 255).astype(np.uint8)
        bg = cv2.medianBlur(sm, min(k, 255 if k <= 255 else 255))
        bg = cv2.GaussianBlur(bg.astype(np.float32), (0, 0), k / 4)
        ref[..., 0] = cv2.resize(bg, (lab.shape[1], lab.shape[0]), interpolation=cv2.INTER_LINEAR)
    diff = lab - ref
    diff[..., 0] *= 0.5  # down-weight brightness so soft shadows matter less
    if empty_top is None:
        diff[..., 0] = np.minimum(diff[..., 0], 0)  # only darker-than-mat counts
    dist = np.linalg.norm(diff, axis=2)
    mask = (dist > thresh).astype(np.uint8) * 255
    # Blank out the markers themselves (they are not items).
    r = int(marker_mm * ppmm * 0.85)
    for x, y in marker_pts:
        cv2.rectangle(mask, (int(x - r), int(y - r)), (int(x + r), int(y + r)), 0, -1)
    k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, k)
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, k, iterations=2)
    return mask, dist


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("image")
    ap.add_argument("--rect", nargs=2, type=float, metavar=("W_MM", "H_MM"))
    ap.add_argument("--empty", help="photo of the empty mat (improves separation)")
    ap.add_argument("--ids", nargs=4, type=int, default=[100, 101, 102, 103],
                    help="marker IDs: top-left top-right bottom-right bottom-left")
    ap.add_argument("--marker-mm", type=float, default=60, help="printed marker side, mm")
    ap.add_argument("--ppmm", type=float, default=3.0, help="output pixels per mm")
    ap.add_argument("--pad-mm", type=float, default=0, help="extra margin outside the marker rectangle")
    ap.add_argument("--thresh", type=float, default=18, help="colour-difference threshold (lower = more sensitive)")
    ap.add_argument("--min-area-mm2", type=float, default=60, help="ignore specks smaller than this")
    ap.add_argument("--out", default="out")
    ap.add_argument("--make-layout", metavar="LAYOUT_JSON",
                    help="record marker positions from IMAGE (all 4 visible, ideally overhead) and exit")
    ap.add_argument("--layout", metavar="LAYOUT_JSON",
                    help="use a recorded layout: works with any 2+ markers visible")
    a = ap.parse_args()

    img = cv2.imread(a.image)
    if img is None:
        sys.exit(f"Can't read {a.image}")
    if a.make_layout:
        if not a.rect:
            sys.exit("--make-layout needs --rect")
        make_layout(img, a.ids, *a.rect, a.make_layout)
        return
    if a.layout:
        with open(a.layout) as f:
            layout = json.load(f)
        warp = lambda im: rectify_layout(im, layout, a.ppmm, a.pad_mm)
    else:
        if not a.rect:
            sys.exit("Need --rect (or --layout)")
        warp = lambda im: rectify(im, a.ids, *a.rect, a.ppmm, a.pad_mm)
    top, marker_pts = warp(img)
    empty_top = None
    if a.empty:
        e = cv2.imread(a.empty)
        if e is None:
            sys.exit(f"Can't read {a.empty}")
        empty_top, _ = warp(e)

    mask, dist = item_mask(top, empty_top, marker_pts, a.marker_mm, a.ppmm, a.thresh)
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    min_px = a.min_area_mm2 * a.ppmm ** 2

    os.makedirs(os.path.join(a.out, "crops"), exist_ok=True)
    overlay = top.copy()
    items = []
    for c in sorted(contours, key=cv2.contourArea, reverse=True):
        if cv2.contourArea(c) < min_px:
            continue
        n = len(items) + 1
        x, y, w, h = cv2.boundingRect(c)
        p = int(8 * a.ppmm)
        x0, y0 = max(x - p, 0), max(y - p, 0)
        x1, y1 = min(x + w + p, top.shape[1]), min(y + h + p, top.shape[0])
        crop_path = os.path.join(a.out, "crops", f"item_{n:02d}.jpg")
        cv2.imwrite(crop_path, top[y0:y1, x0:x1])
        (_, _), (rw, rh), _ = cv2.minAreaRect(c)
        length, width = sorted([rw / a.ppmm, rh / a.ppmm], reverse=True)
        items.append({"item": n, "crop": crop_path,
                      "length_mm": round(length, 1), "width_mm": round(width, 1),
                      "length_in": round(length / 25.4, 2),
                      "area_mm2": round(cv2.contourArea(c) / a.ppmm ** 2)})
        cv2.drawContours(overlay, [c], -1, (0, 0, 255), 2)
        cv2.putText(overlay, f"{n}: {length:.0f}mm", (x, max(y - 6, 14)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 0, 255), 2)

    cv2.imwrite(os.path.join(a.out, "topdown.jpg"), top)
    cv2.imwrite(os.path.join(a.out, "mask.png"), mask)
    cv2.imwrite(os.path.join(a.out, "overlay.jpg"), overlay)
    heat = cv2.applyColorMap(np.clip(dist * 4, 0, 255).astype(np.uint8), cv2.COLORMAP_JET)
    cv2.imwrite(os.path.join(a.out, "difference.jpg"), heat)
    with open(os.path.join(a.out, "items.json"), "w") as f:
        json.dump(items, f, indent=2)
    print(f"{len(items)} items found. See {a.out}/overlay.jpg")
    for it in items:
        print(f"  item {it['item']:2d}: {it['length_mm']:6.1f} x {it['width_mm']:6.1f} mm")


if __name__ == "__main__":
    main()
