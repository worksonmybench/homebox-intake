"""The scan → shoot → read → review → approve path, against a fake Homebox and model."""

import pytest

from intake import labels
from intake.homebox import HomeboxError
from intake.vision import VisionError

from .conftest import jpeg

DRAFT = {
    "items": [
        {"name": "Pin vise", "synonyms": ["pin vice"], "qty": 2, "confidence": 0.95,
         "notes": "Starrett 162"},
        {"name": "Rivet set, assorted", "synonyms": [], "qty": 1, "confidence": 0.3, "notes": ""},
    ],
    "box_label_seen": "B017",
}


def shoot(client, nnn="017", n=1):
    for _ in range(n):
        r = client.post(f"/l/{nnn}/photos", files={"files": ("p.jpg", jpeg(), "image/jpeg")},
                        headers={"Accept": "application/json"})
        assert r.status_code == 200, r.text
    assert client.post(f"/l/{nnn}/done").headers["location"] == f"/l/{nnn}/review"


def form(rows):
    data = {"rows": str(len(rows))}
    for i, (keep, name, qty, desc) in enumerate(rows):
        if keep:
            data[f"keep_{i}"] = "on"
        data |= {f"name_{i}": name, f"qty_{i}": str(qty), f"desc_{i}": desc}
    return data


def test_unknown_label_offers_to_create(client, hb):
    hb.create_location("Garage")
    r = client.get("/l/042")
    assert r.status_code == 200 and "isn't in Homebox yet" in r.text and "Garage" in r.text

    garage = next(iter(hb.locs))
    r = client.post("/l/042/create", data={"kind": "D", "title": "Red chest", "parent": garage})
    assert r.headers["location"] == "/l/042/capture"
    (loc,) = hb.find_label(42)
    assert loc.name == "D042 – Red chest" and loc.path == ("Garage",)
    assert "http://inv.example.test/l/042/capture" in hb.descriptions[loc.id]
    # Creating twice (double tap) doesn't make a second location.
    client.post("/l/042/create", data={"kind": "D", "title": "Red chest"})
    assert len(hb.find_label(42)) == 1


def test_pages_are_not_kept_by_the_browser(client, hb):
    """A reloaded tab must ask the server again: after create, the scan goes to capture."""
    assert client.get("/l/017").headers["cache-control"] == "no-store"
    client.post("/l/017/create", data={"kind": "B", "title": "", "parent": ""})
    assert client.get("/l/017").headers["location"] == "/l/017/capture"
    assert client.get("/l/017/capture").headers["cache-control"] == "no-store"


def test_scan_page_opens_a_container_with_the_camera_ready(client, hb, box):
    assert "camera.js" in client.get("/scan").text
    assert client.get("/static/camera.js").status_code == 200
    assert client.get("/l/017?cam=1").headers["location"] == "/l/017/capture?cam=1"
    hb.create_item("Pin vise", box.id)
    assert "Take out" in client.get("/l/017").text                           # a plain scan: look
    assert client.get("/l/017?cam=1").headers["location"] == "/l/017/capture?cam=1"   # shoot
    r = client.post("/l/018/create", data={"kind": "B", "title": "", "parent": "", "cam": "1"})
    assert r.headers["location"] == "/l/018/capture?cam=1"


def test_pages_move_to_the_secure_address_when_one_is_set(settings, hb, vision):
    from dataclasses import replace
    from fastapi.testclient import TestClient
    from intake.app import create_app
    app = create_app(replace(settings, secure_url="https://inv.example.com"), hb, vision, start_worker=False)
    with TestClient(app, base_url="http://inv.example.test", follow_redirects=False) as c:
        r = c.get("/l/017?cam=1")
        assert r.status_code == 307 and r.headers["location"] == "https://inv.example.com/l/017?cam=1"
        assert c.get("/healthz").status_code == 200
        assert c.get("/static/camera.js").status_code == 200
    with TestClient(app, base_url="https://inv.example.com", follow_redirects=False) as c:
        assert c.get("/").status_code == 200


def test_scan_routes_by_state(client, hb, box):
    assert client.get("/l/017").headers["location"] == "/l/017/capture"
    assert client.get("/l/17").headers["location"] == "/l/17/capture"  # unpadded works too
    hb.create_item("Hammer", box.id)
    r = client.get("/l/017")
    # A container with items shows its own page, which links on to Homebox.
    assert r.status_code == 200 and "Hammer" in r.text
    assert f"http://homebox.test/location/{box.id}" in r.text
    assert client.get("/l/abc").status_code == 422


def test_duplicate_label_number_is_reported(client, hb, box):
    hb.create_location("S017 – Shelf")
    r = client.get("/l/017")
    assert r.status_code == 409 and "share label number 017" in r.text


def test_upload_validation(client, box):
    post = lambda name, data: client.post(  # noqa: E731
        "/l/017/photos", files={"files": (name, data, "image/jpeg")},
        headers={"Accept": "application/json"})
    assert post("x.jpg", b"not an image").status_code == 415
    assert post("big.jpg", b"0" * (1024 * 1024 + 1)).status_code == 413
    assert client.post("/l/017/done").status_code == 400  # nothing to read yet
    assert client.post("/l/099/photos", files={"files": ("p.jpg", jpeg(), "image/jpeg")},
                       headers={"Accept": "application/json"}).status_code == 404


def test_photo_can_be_removed_while_shooting(client, app, box):
    r = client.post("/l/017/photos", files={"files": ("p.jpg", jpeg(), "image/jpeg")},
                    headers={"Accept": "application/json"})
    pid = r.json()["photos"][0]["id"]
    assert client.get(f"/photos/{pid}").headers["content-type"] == "image/jpeg"
    assert client.post(f"/l/017/photos/{pid}/delete").status_code == 303
    assert client.get(f"/photos/{pid}").status_code == 404
    assert not list(app.state.store.root.rglob("*.jpg"))


def test_full_flow(client, app, hb, vision, box):
    vision.draft = DRAFT
    shoot(client, n=2)
    assert client.get("/l/017").headers["location"] == "/l/017/review"  # rescan resumes
    assert "Reading 2 photos" in client.get("/l/017/review").text
    assert client.get("/l/017/status").json() == {"status": "queued"}

    assert app.state.worker.run_once() is True
    assert app.state.worker.run_once() is False
    assert vision.calls == [(2, "B017 – Riveting")]

    page = client.get("/l/017/review").text
    assert 'value="Pin vise"' in page and "Starrett 162\nAlso: pin vice" in page
    assert page.count("Not sure about this one") == 1  # only the 0.3 row
    assert "The label in the photos reads" not in page

    r = client.post("/l/017/approve", data=form([
        (True, "Pin vise", 2, "Starrett 162\nAlso: pin vice"),
        (False, "Rivet set, assorted", 1, ""),
        (True, "Dead blow hammer", 1, "added by hand"),
        (True, "", 1, ""),
    ]))
    assert r.status_code == 303 and r.headers["location"] == f"http://homebox.test/location/{box.id}"

    items = hb.items_in(box.id)
    assert [(i.name, i.quantity) for i in items] == [("Pin vise", 2), ("Dead blow hammer", 1)]
    assert items[0].description == "Starrett 162\nAlso: pin vice"
    assert all(hb.item_tags[i.id] == ["tag-intake:auto"] for i in items)
    photos = hb.photos[box.id]
    assert [p[2] for p in photos] == [True, False]  # first becomes the location's picture
    assert photos[0][0].startswith("B017-") and photos[0][0].endswith("-1.jpg")
    assert photos[0][1] == jpeg()  # the original, not the downsized copy

    # Job is finished: the label now shows the container's page.
    assert client.get("/l/017").status_code == 200
    assert client.post("/l/017/approve", data=form([(True, "Again", 1, "")])).status_code == 303
    assert len(hb.items_in(box.id)) == 2


def test_label_mismatch_warns(client, app, vision, box):
    vision.draft = DRAFT | {"box_label_seen": "B018"}
    shoot(client)
    app.state.worker.run_once()
    assert "The label in the photos reads <strong>B018</strong>" in client.get("/l/017/review").text


def test_reshoot_of_filled_box_preunticks_known_items(client, app, hb, vision, box):
    hb.create_item("pin vise", box.id)
    vision.draft = DRAFT
    assert "already has 1 item" in client.get("/l/017/capture").text
    shoot(client)
    app.state.worker.run_once()
    page = client.get("/l/017/review").text
    assert "An item with this name is already in this container" in page
    assert 'name="keep_0" aria-label="Keep Pin vise"\n             checked' not in page
    assert 'name="keep_1" aria-label="Keep Rivet set, assorted"\n             checked' in page


def test_vision_failure_can_be_retried(client, app, vision, box):
    vision.error = VisionError("vision API unreachable", raw="partial")
    shoot(client)
    app.state.worker.run_once()
    assert "vision API unreachable" in client.get("/l/017/review").text
    assert app.state.db.active_job(17)["raw_response"] == "partial"

    vision.error, vision.draft = None, DRAFT
    client.post("/l/017/retry")
    app.state.worker.run_once()
    assert 'value="Pin vise"' in client.get("/l/017/review").text


def test_approve_resumes_after_homebox_failure_without_duplicates(client, app, hb, vision, box):
    vision.draft = DRAFT
    shoot(client)
    app.state.worker.run_once()
    rows = [(True, "Pin vise", 2, ""), (True, "Bucking bar", 1, "renamed"), (True, "Extra", 1, "")]
    hb.fail_on_item = "Bucking bar"
    r = client.post("/l/017/approve", data=form(rows))
    assert r.headers["location"] == "/l/017/review?error=1"
    assert [i.name for i in hb.items_in(box.id)] == ["Pin vise"]

    page = client.get("/l/017/review?error=1").text
    assert "failed partway" in page and 'value="Bucking bar"' in page  # the edit survived
    assert page.count("Already written to Homebox") == 1
    assert "Change photos" not in page  # too late to change the shoot

    hb.fail_on_item = None
    assert client.post("/l/017/approve", data=form(rows)).status_code == 303
    assert [i.name for i in hb.items_in(box.id)] == ["Pin vise", "Bucking bar", "Extra"]
    assert len(hb.photos[box.id]) == 1


def test_interrupted_job_is_requeued_on_start(app, client, vision, box):
    vision.draft = DRAFT
    shoot(client)
    assert app.state.db.claim_next()["status"] == "processing"  # then the process dies
    assert app.state.db.requeue_interrupted() == 1
    assert app.state.worker.run_once() is True
    assert app.state.db.active_job(17)["status"] == "review"


def test_discard_and_home(client, app, vision, box):
    vision.draft = DRAFT
    shoot(client)
    assert "B017 – Riveting" in client.get("/").text
    client.post("/l/017/discard")
    assert "Nothing waiting" in client.get("/").text
    assert client.get("/go?n=b17").headers["location"] == "/l/017"
    assert client.get("/healthz").json() == {"ok": True}


def split_photo() -> bytes:
    """800x600: left half red, right half blue, so a cut-out's colour says where it came from."""
    import io

    from PIL import Image
    img = Image.new("RGB", (800, 600), (200, 30, 30))
    img.paste((30, 30, 200), (400, 0, 800, 600))
    out = io.BytesIO()
    img.save(out, "JPEG", quality=95)
    return out.getvalue()


def colour_of(jpeg_bytes: bytes) -> tuple[tuple[int, int], tuple[int, int, int]]:
    import io

    from PIL import Image
    img = Image.open(io.BytesIO(jpeg_bytes)).convert("RGB")
    return img.size, img.getpixel((img.width // 2, img.height // 2))


LOCATED = {"box_label_seen": "", "items": [
    {"name": "Red thing", "synonyms": [], "qty": 1, "confidence": 0.9, "notes": "",
     "photo": 1, "box": [0.05, 0.1, 0.35, 0.9]},
    {"name": "Blue thing", "synonyms": [], "qty": 1, "confidence": 0.9, "notes": "",
     "photo": 1, "box": [0.6, 0.1, 0.95, 0.9]},
    {"name": "No box", "synonyms": [], "qty": 1, "confidence": 0.9, "notes": "",
     "photo": 1, "box": []},
    {"name": "Photo that does not exist", "synonyms": [], "qty": 1, "confidence": 0.9,
     "notes": "", "photo": 7, "box": [0.1, 0.1, 0.5, 0.5]},
]}


def test_each_item_gets_its_cut_out(client, app, hb, vision, box):
    vision.draft = LOCATED
    client.post("/l/017/photos", files={"files": ("p.jpg", split_photo(), "image/jpeg")})
    client.post("/l/017/done")
    app.state.worker.run_once()

    page = client.get("/l/017/review").text
    assert page.count('class="crop"') == 2  # only the rows with a usable box and photo
    src = page.split('class="crop"')[1].split('src="')[1].split('"')[0]
    size, colour = colour_of(client.get(src).content)
    assert colour[0] > 150 and colour[2] < 90          # the red half
    assert size[0] < size[1]                           # a tall box, not the whole photo
    assert client.get("/photos/1/crop?box=1,2").status_code == 422
    assert client.get("/photos/999/crop?box=0,0,1,1").status_code == 404

    rows = [(True, i["name"], 1, "") for i in LOCATED["items"]]
    rows[0] = (True, "Red thing, renamed", 1, "")      # an edit keeps its cut-out
    assert client.post("/l/017/approve", data=form(rows)).status_code == 303
    items = {i.name: i for i in hb.items_in(box.id)}
    assert len(items) == 4
    red, blue = hb.photos[items["Red thing, renamed"].id], hb.photos[items["Blue thing"].id]
    assert len(red) == len(blue) == 1 and red[0][2] is True     # primary picture
    assert colour_of(red[0][1])[1][0] > 150 and colour_of(blue[0][1])[1][2] > 150
    # Cut from the original (800 px wide), not the 400 px review copy: 30% of 800 plus margin.
    assert colour_of(red[0][1])[0][0] > 240
    assert items["No box"].id not in hb.photos
    assert items["Photo that does not exist"].id not in hb.photos
    assert len(hb.photos[box.id]) == 1                 # the full photo still goes on the box


def test_cut_out_is_not_lost_or_doubled_when_homebox_fails(client, app, hb, vision, box):
    vision.draft = LOCATED
    client.post("/l/017/photos", files={"files": ("p.jpg", split_photo(), "image/jpeg")})
    client.post("/l/017/done")
    app.state.worker.run_once()
    rows = [(True, i["name"], 1, "") for i in LOCATED["items"][:2]]

    real_attach, calls = hb.attach_photo, []

    def failing(entity_id, filename, content, primary=False, mime="image/jpeg"):
        calls.append(entity_id)
        if len(calls) == 1:
            from intake.homebox import HomeboxError
            raise HomeboxError("boom")
        real_attach(entity_id, filename, content, primary, mime)

    hb.attach_photo = failing
    assert client.post("/l/017/approve", data=form(rows)).headers["location"].endswith("error=1")
    assert [i.name for i in hb.items_in(box.id)] == ["Red thing"]   # created, picture failed
    assert client.post("/l/017/approve", data=form(rows)).status_code == 303
    items = hb.items_in(box.id)
    assert [i.name for i in items] == ["Red thing", "Blue thing"]   # nothing created twice
    assert [len(hb.photos[i.id]) for i in items] == [1, 1]          # and both have a picture


def mat_photo() -> bytes:
    """A green mat, 1000x800, with one white item at x 300-500, y 400-700."""
    import io

    from PIL import Image
    img = Image.new("RGB", (1000, 800), (40, 160, 70))
    img.paste((235, 235, 235), (300, 400, 500, 700))
    out = io.BytesIO()
    img.save(out, "JPEG", quality=95)
    return out.getvalue()


def test_boxes_are_snapped_to_the_item_on_a_mat():
    from intake.cutout import refine
    # Shifted up and too narrow, the way the model's boxes come back.
    (box,) = refine(mat_photo(), [[0.32, 0.30, 0.47, 0.70]])
    assert box == pytest.approx([0.30, 0.50, 0.50, 0.875], abs=0.01)
    # A box over bare mat, and any box on a photo that isn't a mat shot, stay as they came.
    assert refine(mat_photo(), [[0.7, 0.1, 0.9, 0.3]]) == [[0.7, 0.1, 0.9, 0.3]]
    assert refine(jpeg(color=(128, 128, 128)), [[0.1, 0.1, 0.5, 0.5]]) == [[0.1, 0.1, 0.5, 0.5]]
    assert refine(b"not a photo", [[0.1, 0.1, 0.5, 0.5]]) == [[0.1, 0.1, 0.5, 0.5]]


def test_worker_tightens_boxes_before_review(client, app, vision, box):
    vision.draft = {"box_label_seen": "", "items": [
        {"name": "White block", "synonyms": [], "qty": 1, "confidence": 0.9, "notes": "",
         "photo": 1, "box": [0.32, 0.30, 0.47, 0.70]}]}
    client.post("/l/017/photos", files={"files": ("p.jpg", mat_photo(), "image/jpeg")})
    client.post("/l/017/done")
    app.state.worker.run_once()
    page = client.get("/l/017/review").text
    left, top, right, bottom = map(float, page.split("crop?box=")[1].split('"')[0].split(","))
    assert (left, top, right, bottom) == pytest.approx((0.30, 0.50, 0.50, 0.875), abs=0.01)


# --- re-reading a row on the review page --------------------------------------------

def reviewed(client, app, vision):
    """B017 shot once and read, with one located row."""
    vision.draft = {"box_label_seen": "", "items": [
        {"name": "Rubber O-ring", "synonyms": ["washer"], "qty": 1, "confidence": 0.3,
         "notes": "About 12 mm (0.5 in) long.", "photo": 1, "box": [0.2, 0.2, 0.5, 0.5]}]}
    shoot(client)
    app.state.worker.run_once()


def test_retyped_name_rewrites_the_notes(client, app, vision, box):
    reviewed(client, app, vision)
    vision.item = {"name": "ignored", "synonyms": ["pinion", "32 pitch gear"],
                   "notes": "12 teeth, 32 pitch, 5 mm bore."}
    r = client.post("/l/017/rows/0/identify", headers={"Accept": "application/json"},
                    data={"name": "12T 32P gear, 5mm shaft",
                          "desc": "About 12 mm (0.5 in) long.\nAlso: washer"})
    assert r.status_code == 200, r.text
    assert r.json()["name"] == "12T 32P gear, 5mm shaft"       # the owner's wording stands
    assert r.json()["description"] == ("12 teeth, 32 pitch, 5 mm bore. About 12 mm (0.5 in) long."
                                       "\nAlso: pinion, 32 pitch gear")
    asked = vision.described[-1]
    assert asked["name"] == "12T 32P gear, 5mm shaft" and asked["closeup"] is None
    assert asked["cutout"][:2] == b"\xff\xd8"                   # its cut-out went along


def test_close_up_rereads_the_row_and_lands_on_the_item(client, app, hb, vision, box):
    reviewed(client, app, vision)
    vision.item = {"name": "REV 12T pinion gear", "synonyms": [], "notes": "REV-41-1660"}
    r = client.post("/l/017/rows/0/identify", headers={"Accept": "application/json"},
                    data={"desc": ""}, files={"closeup": ("c.jpg", jpeg(), "image/jpeg")})
    assert r.status_code == 200, r.text
    assert r.json()["name"] == "REV 12T pinion gear"
    pid = r.json()["closeup"]["id"]
    assert vision.described[-1]["closeup"] is not None and vision.described[-1]["name"] == ""
    assert app.state.db.get_photo(pid)["source"] == "closeup"
    assert "Close-up" in client.get("/l/017/review").text

    data = form([(True, "REV 12T pinion gear", 2, "REV-41-1660")]) | {"closeups_0": str(pid)}
    assert client.post("/l/017/approve", data=data).status_code == 303
    item = hb.items[box.id][0]
    names = [(name, primary) for name, _, primary, _ in hb.photos[item.id]]
    assert names == [("item.jpg", True), (f"closeup-{pid}.jpg", False)]
    assert len(hb.photos[box.id]) == 1                           # the close-up isn't on the box too


def test_reread_needs_something_new_and_a_job_in_review(client, app, vision, box):
    assert client.post("/l/017/rows/0/identify", data={"name": "x"},
                       headers={"Accept": "application/json"}).status_code == 409
    reviewed(client, app, vision)
    assert client.post("/l/017/rows/0/identify", data={"name": "  "},
                       headers={"Accept": "application/json"}).status_code == 400
    vision.error = VisionError("api down")
    r = client.post("/l/017/rows/0/identify", data={"name": "Gear"},
                    headers={"Accept": "application/json"})
    assert r.status_code == 502 and "api down" in r.json()["error"]
    # a row added by hand has no cut-out; the name alone is enough
    vision.error = None
    assert client.post("/l/017/rows/7/identify", data={"name": "Gear"},
                       headers={"Accept": "application/json"}).json()["name"] == "Gear"
    assert vision.described[-1]["cutout"] is None


# --- one item on its own, no label --------------------------------------------------

def test_own_item_is_read_reviewed_and_written(client, app, hb, vision, settings):
    bench = hb.create_location("Workbench")
    page = client.get("/item").text
    assert "Workbench" in page and 'href="/item"' in client.get("/").text
    vision.item = {"name": "Bench power supply, Rigol DP832", "synonyms": ["PSU"],
                   "notes": "DP832, 195 W, 3 channels", "confidence": 0.9}
    r = client.post("/item", data={"location_id": bench.id},
                    files=[("files", ("a.jpg", jpeg(), "image/jpeg")),
                           ("files", ("b.png", jpeg(color=(9, 9, 9)), "image/jpeg"))])
    assert r.status_code == 200, r.text
    assert "Rigol DP832" in r.text and "Also: PSU" in r.text
    assert len(vision.owned[-1]["photos"]) == 2 and vision.owned[-1]["location"] == "Workbench"
    token = r.text.split('action="/item/')[1].split("/")[0]
    assert client.get(f"/item/{token}/photo/1").content[:2] == b"\xff\xd8"

    r = client.post(f"/item/{token}/create",
                    data={"name": "Bench power supply, Rigol DP832", "qty": "1", "desc": "DP832"})
    assert r.status_code == 303 and r.headers["location"] == hb.location_url(bench.id)
    item = hb.items[bench.id][0]
    assert (item.name, item.quantity, item.description) == ("Bench power supply, Rigol DP832", 1, "DP832")
    assert [(n, primary) for n, _, primary, _ in hb.photos[item.id]] == [
        ("photo-1.jpg", True), ("photo-2.png", False)]
    assert hb.item_tags[item.id] == ["tag-intake:auto"]
    assert not (settings.data_dir / "single" / token).exists()       # cleaned up
    assert client.post(f"/item/{token}/create", data={"name": "x"}).status_code == 404


def test_own_item_needs_a_place_a_photo_and_a_working_read(client, hb, vision, settings):
    bench = hb.create_location("Workbench")
    shot = [("files", ("a.jpg", jpeg(), "image/jpeg"))]
    assert client.post("/item", data={"location_id": "nope"}, files=shot).status_code == 400
    assert client.post("/item", data={"location_id": bench.id},
                       files=[("files", ("a.jpg", b"junk", "image/jpeg"))]).status_code == 415
    vision.error = VisionError("api down")
    r = client.post("/item", data={"location_id": bench.id}, files=shot)
    assert r.status_code == 502 and "api down" in r.text
    assert not any((settings.data_dir / "single").iterdir())          # nothing left behind
    assert client.get("/item/" + "0" * 32 + "/photo/0").status_code == 404
    assert client.post("/item/../../etc/create", data={"name": "x"}).status_code in (404, 405, 422)


def test_own_item_resumes_after_homebox_failure(client, hb, vision):
    bench = hb.create_location("Workbench")
    r = client.post("/item", data={"location_id": bench.id},
                    files=[("files", ("a.jpg", jpeg(), "image/jpeg")),
                           ("files", ("b.jpg", jpeg(), "image/jpeg"))])
    token = r.text.split('action="/item/')[1].split("/")[0]
    real, calls = hb.attach_photo, []

    def flaky(entity_id, filename, content, primary=False, mime="image/jpeg"):
        calls.append(filename)
        if len(calls) == 2:
            raise HomeboxError("boom")
        real(entity_id, filename, content, primary, mime)

    hb.attach_photo = flaky
    assert client.post(f"/item/{token}/create", data={"name": "Vise"}).status_code == 502
    assert client.post(f"/item/{token}/create", data={"name": "Vise"}).status_code == 303
    assert len(hb.items[bench.id]) == 1                               # not created twice
    assert [n for n, *_ in hb.photos[hb.items[bench.id][0].id]] == ["photo-1.jpg", "photo-2.jpg"]


# --- a place without a label: a workbench, a lab shelf --------------------------------

def test_unlabelled_place_goes_through_the_normal_flow(client, app, hb, vision):
    lab = hb.create_location("Home lab")
    hb.create_location(labels.location_name("B", 17, "Riveting"))
    page = client.get("/place").text
    assert "Home lab" in page and 'href="/place"' in client.get("/").text
    assert page.split('id="where"')[1].split("</select>")[0].count("B017") == 0   # labelled ones are not offered

    # a new place inside an existing one
    r = client.post("/place", data={"title": "Lab workbench", "parent": lab.id})
    assert r.status_code == 303
    nnn = r.headers["location"].split("/")[2]
    assert int(nnn) >= 900001 and r.headers["location"] == f"/l/{nnn}/capture"
    bench = next(l for l in hb.locations() if l.name == "Lab workbench")
    assert bench.path == ("Home lab",)
    assert "Lab workbench" in client.get(f"/l/{nnn}/capture").text

    vision.draft = {"box_label_seen": "B017", "items": [
        {"name": "Oscilloscope", "synonyms": ["scope"], "qty": 1, "confidence": 0.9, "notes": ""}]}
    shoot(client, nnn=nnn)
    app.state.worker.run_once()
    review = client.get(f"/l/{nnn}/review").text
    assert "Oscilloscope" in review and "The label in the photos reads" not in review
    assert client.post(f"/l/{nnn}/approve",
                       data=form([(True, "Oscilloscope", 1, "")])).status_code == 303
    assert [i.name for i in hb.items[bench.id]] == ["Oscilloscope"]
    assert hb.photos[bench.id][0][0].startswith("Lab-workbench-")

    # picking it again gives the same number, and its page still works
    again = client.post("/place", data={"location_id": bench.id})
    assert again.headers["location"] == f"/l/{nnn}/capture"


def test_place_rules(client, hb):
    box = hb.create_location(labels.location_name("B", 17, "Riveting"))
    assert client.post("/place", data={}).status_code == 400
    assert client.post("/place", data={"location_id": box.id}).status_code == 400     # has a label
    assert client.post("/place", data={"title": "B020 spares"}).status_code == 400    # looks like one
    assert client.post("/place", data={"title": "Shelf", "parent": "nope"}).status_code == 400
    assert client.get("/l/900555").status_code == 404                                 # never allotted
    assert client.post("/l/900555/create", data={"kind": "B"}).status_code == 404
    assert client.get("/labels.csv?from=900000&to=900010").status_code == 400
