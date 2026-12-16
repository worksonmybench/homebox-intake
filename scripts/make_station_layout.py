"""Write the station's marker layout from a shot of the empty mat.

    uv run --with scipy python scripts/make_station_layout.py SHOT.jpg [--top-mm 771]

The markers don't have to sit on a rectangle and nothing has to be measured: the layout is
the top-down view in which every marker comes out as a square of its known size. That fixes
the shape well and the overall scale to a few percent. To pin the scale, measure centre to
centre between the two top markers (100 and 101) with a tape and pass --top-mm.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import cv2
import numpy as np
from scipy.optimize import least_squares

sys.path.insert(0, str(Path(__file__).parent.parent))
from intake import segment  # noqa: E402


def solve(found: dict[int, np.ndarray], ids: list[int], marker_mm: float, width: int) -> dict[int, np.ndarray]:
    scale0 = marker_mm / np.mean([np.linalg.norm(found[i][0] - found[i][1]) for i in ids])

    def mapped(p, pts):
        H = np.array([[p[0], p[1], p[2]], [p[3], p[4], p[5]], [p[6] / width, p[7] / width, 1.0]])
        return cv2.perspectiveTransform(pts.reshape(-1, 1, 2).astype(np.float64), H).reshape(-1, 2)

    def residuals(p):
        out = []
        for i in ids:
            q = mapped(p, found[i])
            out += [np.linalg.norm(q[k] - q[(k + 1) % 4]) - marker_mm for k in range(4)]
            out += [np.linalg.norm(q[0] - q[2]) - marker_mm * 2 ** 0.5,
                    np.linalg.norm(q[1] - q[3]) - marker_mm * 2 ** 0.5]
        return out

    fit = least_squares(residuals, [scale0, 0, 0, 0, scale0, 0, 0, 0],
                        x_scale=[scale0, scale0, 1, scale0, scale0, 1, 1e-2, 1e-2])
    pts = {i: mapped(fit.x, found[i]) for i in ids}
    # Marker ids[0] at the origin with ids[1] along +x, then everything shifted to start at 0,0.
    c0, c1 = pts[ids[0]].mean(0), pts[ids[1]].mean(0)
    a = -np.arctan2(c1[1] - c0[1], c1[0] - c0[0])
    R = np.array([[np.cos(a), -np.sin(a)], [np.sin(a), np.cos(a)]])
    pts = {i: (v - c0) @ R.T for i, v in pts.items()}
    low = np.vstack(list(pts.values())).min(axis=0)
    return {i: v - low for i, v in pts.items()}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("image")
    ap.add_argument("--ids", nargs=4, type=int, default=[100, 101, 102, 103])
    ap.add_argument("--marker-mm", type=float, default=20.0)
    ap.add_argument("--top-mm", type=float, help="measured centre-to-centre distance, first to second id")
    ap.add_argument("--out", default=str(segment.DEFAULT_LAYOUT))
    a = ap.parse_args()

    img = cv2.imread(a.image)
    if img is None:
        sys.exit(f"can't read {a.image}")
    found = segment.find_markers(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY))
    missing = [i for i in a.ids if i not in found]
    if missing:
        sys.exit(f"the layout shot must show all four markers; missing {missing}")
    pts = solve(found, a.ids, a.marker_mm, img.shape[1])
    top = float(np.linalg.norm(pts[a.ids[0]].mean(0) - pts[a.ids[1]].mean(0)))
    factor = a.top_mm / top if a.top_mm else 1.0
    pts = {i: v * factor for i, v in pts.items()}
    high = np.vstack(list(pts.values())).max(axis=0)
    layout = {"rect_mm": [round(float(high[0]), 1), round(float(high[1]), 1)], "ids": a.ids,
              "marker_mm": a.marker_mm, "source": Path(a.image).name,
              "scale": "measured" if a.top_mm else "from marker size",
              "markers": {str(i): pts[i].round(2).tolist() for i in a.ids}}
    Path(a.out).write_text(json.dumps(layout, indent=2) + "\n")
    print(f"wrote {a.out}: {layout['rect_mm'][0]} x {layout['rect_mm'][1]} mm, "
          f"top markers {top * factor:.1f} mm apart ({layout['scale']})")


if __name__ == "__main__":
    main()
