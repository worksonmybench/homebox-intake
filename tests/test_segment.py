"""Station segmentation: markers -> top-down view -> numbered item regions, and how the
worker uses them. The station shot is synthetic: a green mat, four markers, dark items,
seen with a slight tilt."""

from __future__ import annotations

import cv2
import numpy as np
import pytest

from intake import labels, segment
from intake.vision import Draft, outlines_note
from intake.worker import use_regions

PX = 4            # synthetic camera: pixels per mm before the tilt
MAT = (70, 180, 45)          # BGR
LAYOUT = {"rect_mm": [620.0, 420.0], "ids": [100, 101, 102, 103], "marker_mm": 20.0,
          "markers": {str(i): [[x, y], [x + 20, y], [x + 20, y + 20], [x, y + 20]]
                      for i, (x, y) in zip((100, 101, 102, 103),
                                           ((0, 0), (600, 0), (600, 400), (0, 400)))}}
# name -> (left, top, width, height) in mm on the mat
ITEMS = {"wrench": (100, 100, 150, 30), "block": (400, 250, 60, 60)}


def station_shot(items=ITEMS, markers=(100, 101, 102, 103)) -> bytes:
    margin = 15       # mm of mat outside the markers
    w, h = int((620 + 2 * margin) * PX), int((420 + 2 * margin) * PX)
    img = np.full((h, w, 3), MAT, np.uint8)
    at = lambda mm: int((mm + margin) * PX)
    dictionary = cv2.aruco.getPredefinedDictionary(segment.DICTIONARY)
    for i in markers:
        x, y = LAYOUT["markers"][str(i)][0]
        cv2.rectangle(img, (at(x - 5), at(y - 5)), (at(x + 25), at(y + 25)), (255, 255, 255), -1)
        img[at(y):at(y) + 20 * PX, at(x):at(x) + 20 * PX] = cv2.cvtColor(
            cv2.aruco.generateImageMarker(dictionary, i, 20 * PX), cv2.COLOR_GRAY2BGR)
    for x, y, iw, ih in items.values():
        cv2.rectangle(img, (at(x), at(y)), (at(x + iw), at(y + ih)), (40, 40, 40), -1)
    # A camera that isn't quite square to the mat.
    src = np.float32([[0, 0], [w, 0], [w, h], [0, h]])
    dst = np.float32([[0, 0], [w, 12], [w - 30, h], [20, h - 10]])
    img = cv2.warpPerspective(img, cv2.getPerspectiveTransform(src, dst), (w, h),
                              borderValue=MAT)
    return cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 92])[1].tobytes()


def test_items_come_back_as_numbered_regions_with_sizes():
    found = segment.segment(station_shot(), LAYOUT)
    assert found.markers_used == 4
    assert [r.number for r in found.regions] == [1, 2]
    wrench, block = found.regions            # reading order: the wrench is higher up
    assert wrench.length_mm == pytest.approx(150, abs=4) and wrench.width_mm == pytest.approx(30, abs=4)
    assert block.length_mm == pytest.approx(60, abs=4) and block.width_mm == pytest.approx(60, abs=4)
    for r in found.regions:
        assert 0 <= r.box[0] < r.box[2] <= 1 and 0 <= r.box[1] < r.box[3] <= 1
    assert wrench.box[2] < block.box[0] and wrench.box[3] < block.box[1]
    assert found.annotated[:2] == b"\xff\xd8"


def test_two_markers_are_enough_and_one_is_not():
    assert len(segment.segment(station_shot(markers=(100, 102)), LAYOUT).regions) == 2
    assert segment.segment(station_shot(markers=(101,)), LAYOUT) is None
    assert segment.segment(b"not a photo", LAYOUT) is None


def test_empty_mat_has_no_regions():
    assert segment.segment(station_shot(items={}), LAYOUT).regions == []


def test_shipped_layout_loads(tmp_path):
    layout = segment.load_layout()
    assert sorted(layout["markers"]) == ["100", "101", "102", "103"]
    assert segment.load_layout(tmp_path / "missing.json") is None


def region(number, box, length=120.0):
    return segment.Region(number=number, box=box, length_mm=length, width_mm=20.0)


def test_use_regions_takes_the_outline_box_and_size():
    draft = Draft.model_validate({"box_label_seen": "", "items": [
        {"name": "Wrench", "photo": 1, "region": 2, "box": [0.1, 0.1, 0.2, 0.2], "notes": "Bahco"},
        {"name": "Left half", "photo": 1, "region": 1, "box": [0.5, 0.5, 0.6, 0.6]},
        {"name": "Right half", "photo": 1, "region": 1, "box": [0.6, 0.5, 0.7, 0.6]},
        {"name": "No such outline", "photo": 1, "region": 9, "box": [0.8, 0.8, 0.9, 0.9]},
        {"name": "Phone item", "photo": 2, "region": 1, "box": [0.3, 0.3, 0.4, 0.4]},
        {"name": "Coil, no number given", "photo": 1, "region": 0, "box": [0.42, 0.72, 0.6, 0.9]}]})
    exact = use_regions(draft, {1: [region(1, [0.5, 0.5, 0.7, 0.6]),
                                    region(2, [0.11, 0.12, 0.31, 0.19]),
                                    region(3, [0.4, 0.7, 0.6, 0.9], length=179.0)]})
    wrench, left, right, missing, phone, coil = draft.items
    assert exact == {0, 1, 2, 5}
    assert coil.region == 3 and coil.box == [0.4, 0.7, 0.6, 0.9] and "179 mm" in coil.notes
    assert wrench.box == [0.11, 0.12, 0.31, 0.19]
    assert wrench.notes == "Bahco About 120 mm (4.7 in) long."
    assert left.box == [0.5, 0.5, 0.6, 0.6] and right.box == [0.6, 0.5, 0.7, 0.6]   # shared outline
    assert {1, 2} <= exact                    # ...so their boxes are not snapped to the mat
    assert left.notes == ""
    assert missing.region == 0 and missing.box == [0.8, 0.8, 0.9, 0.9]
    assert phone.region == 0 and phone.box == [0.3, 0.3, 0.4, 0.4]


def test_prompt_mentions_outlines_only_for_station_shots():
    assert outlines_note(frozenset()) == ""
    assert "Photo 2 was taken" in outlines_note({2})
    assert "Photo 1 and Photo 3 were taken" in outlines_note({1, 3})


def test_worker_shows_the_model_the_outlined_station_shot(app, client, hb, vision):
    hb.create_location(labels.location_name("B", 17, "Riveting"))
    db, store, worker = app.state.db, app.state.store, app.state.worker
    worker.layout = LAYOUT
    shot = station_shot()
    for _ in range(2):
        assert client.post("/l/017/photos", files={"files": ("p.jpg", shot, "image/jpeg")},
                           headers={"Accept": "application/json"}).status_code == 200
    job = db.active_job(17)
    first, second = db.photos(job["id"])
    with db.conn() as c:              # the first one came from the station, the second is a phone copy
        c.execute("UPDATE photos SET source='station' WHERE id=?", (first["id"],))
    client.post("/l/017/done")
    vision.draft = {"box_label_seen": "", "items": [
        {"name": "Wrench", "photo": 1, "region": 1, "box": [0.4, 0.4, 0.5, 0.5]}]}
    assert worker.run_once()

    assert vision.numbered == frozenset({1})
    plain = [store.small(17, job["id"], p["stem"]).read_bytes() for p in (first, second)]
    assert vision.images[0] != plain[0] and vision.images[1] == plain[1]
    page = client.get("/l/017/review").text
    box = [float(n) for n in page.split("crop?box=")[1].split('"')[0].split(",")]
    assert box == pytest.approx(segment.segment(shot, LAYOUT).regions[0].box, abs=0.001)
    assert "mm (" in page and "in) long." in page


def test_joined_items_keep_their_own_part_of_a_shared_outline():
    draft = Draft.model_validate({"box_label_seen": "", "items": [
        {"name": "Valve", "photo": 1, "region": 1, "box": [0.6, 0.38, 0.80, 0.56]},
        {"name": "Tubing", "photo": 1, "region": 1, "box": [0.2, 0.1, 0.7, 0.7]}]})
    exact = use_regions(draft, {1: [region(1, [0.22, 0.17, 0.74, 0.70])]})
    valve, tubing = draft.items
    assert exact == {0, 1}
    assert valve.box == [0.6, 0.38, 0.74, 0.56]          # trimmed to the outline, not grown
    assert tubing.box == [0.22, 0.17, 0.7, 0.7]
    assert "mm" not in valve.notes                        # the outline's size is the group's


def test_touching_items_the_model_gave_no_outline_stay_apart():
    """Two boxes pushed together are one outline. The model numbers one and leaves the other
    at 0: neither may take the whole outline, and neither may be grown over the pair."""
    import numpy as np
    pair = segment.Region(number=1, box=[0.1, 0.1, 0.7, 0.5], length_mm=300.0, width_mm=200.0,
                          outline=np.array([[0.1, 0.1], [0.4, 0.1], [0.4, 0.2], [0.7, 0.2],
                                            [0.7, 0.5], [0.4, 0.5], [0.4, 0.4], [0.1, 0.4]]))
    draft = Draft.model_validate({"box_label_seen": "", "items": [
        {"name": "Screw kit", "photo": 1, "region": 1, "box": [0.11, 0.11, 0.4, 0.39]},
        {"name": "LED strip", "photo": 1, "region": 0, "box": [0.4, 0.21, 0.69, 0.49]},
        {"name": "On the mat by itself", "photo": 1, "region": 0, "box": [0.8, 0.8, 0.9, 0.9]}]})
    exact = use_regions(draft, {1: [pair]})
    kit, strip, loose = draft.items
    assert exact == {0, 1}
    assert kit.box == [0.1, 0.1, 0.4, 0.39]          # let out to the outline's own edges...
    assert strip.box == pytest.approx([0.4, 0.21, 0.7, 0.5], abs=0.005)   # ...not past where the other begins
    assert "mm" not in kit.notes                     # the outline's size is the pair's, not its
    assert loose.region == 0 and loose.box == [0.8, 0.8, 0.9, 0.9]


def test_items_covering_most_of_the_mat_do_not_become_one_region():
    # White and grey things over more than half the mat, as in a layout of big packages.
    items = {"bag 1": (30, 30, 190, 330), "bag 2": (235, 30, 190, 330),
             "box": (440, 30, 150, 200), "fan": (470, 270, 80, 80)}
    img = cv2.imdecode(np.frombuffer(station_shot(items), np.uint8), 1)
    dark = img.max(axis=2) < 80
    dark[:, int(img.shape[1] * 0.70):] = False          # the fan (and right markers) stay dark
    dark[:int(img.shape[0] * 0.09)] = False               # leave the markers alone
    dark[int(img.shape[0] * 0.89):] = False
    img[dark] = (245, 245, 245)
    found = segment.segment(cv2.imencode(".jpg", img)[1].tobytes(), LAYOUT)
    sizes = sorted(round(r.length_mm) for r in found.regions)
    assert len(sizes) == 4, sizes
    assert sizes[0] == pytest.approx(80, abs=5) and sizes[-1] == pytest.approx(330, abs=8)


def test_markers_seen_counts_the_layout_markers():
    assert segment.markers_seen(station_shot(), LAYOUT) == (4, 4)
    assert segment.markers_seen(station_shot(markers=(102, 103)), LAYOUT) == (2, 4)
    assert segment.markers_seen(b"junk", LAYOUT) == (0, 4)


def test_markers_missing_names_the_corners():
    assert segment.markers_missing(station_shot(), LAYOUT) == []
    assert segment.markers_missing(station_shot(markers=(101, 102, 103)), LAYOUT) == ["top left"]
    assert segment.markers_missing(station_shot(markers=(100, 103)), LAYOUT) == ["top right", "bottom right"]
