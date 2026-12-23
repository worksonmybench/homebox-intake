"""The real client against a real Homebox. Skipped unless HOMEBOX_TEST_URL and
HOMEBOX_TEST_API_KEY point at a scratch instance (scripts/scratch-homebox.sh starts one).
Never point these at the live inventory: the tests create locations and items."""

import os
import uuid

import pytest

from intake.homebox import Homebox, HomeboxError

from .conftest import jpeg

URL, KEY = os.environ.get("HOMEBOX_TEST_URL"), os.environ.get("HOMEBOX_TEST_API_KEY")
pytestmark = pytest.mark.skipif(not (URL and KEY), reason="no scratch Homebox configured")


@pytest.fixture
def hb():
    client = Homebox(URL, KEY, "http://homebox.example")
    yield client
    client.close()


def unused_number(hb) -> int:
    used = {l.label[1] for l in hb.locations() if l.label}
    return next(n for n in range(9000, 99999) if n not in used)


def test_round_trip(hb):
    assert hb.status()["health"] is True
    n = unused_number(hb)
    assert hb.find_label(n) == []

    parent = hb.create_location(f"Rack {uuid.uuid4().hex[:6]}")
    box = hb.create_location(f"B{n} – Riveting", parent.id, "Label. [Re-shoot](http://x/l/1)")
    (found,) = hb.find_label(n)
    assert found.id == box.id and found.path == (parent.name,)
    assert found.display_path == f"{parent.name} → B{n} – Riveting"
    assert hb.items_in(box.id) == []
    assert hb.location_url(box.id) == f"http://homebox.example/location/{box.id}"

    tag = hb.ensure_tag("intake:auto")
    assert hb.ensure_tag("intake:auto") == tag
    item = hb.create_item("Pin vise", box.id, 2, "Starrett 162\nAlso: pin vice", [tag])
    hb.create_item("é" * 400, box.id, 1, "d" * 3000)  # over both limits: clipped, not refused
    items = hb.items_in(box.id)
    assert {(i.name, i.quantity) for i in items} >= {("Pin vise", 2)}
    assert next(i for i in items if i.id == item.id).description.endswith("pin vice")
    assert max(len(i.name.encode()) for i in items) == 255
    assert max(len(i.description.encode()) for i in items) == 1000

    assert hb.has_photo(box.id) is False
    hb.attach_photo(box.id, f"B{n}-1.jpg", jpeg(), primary=True)
    assert hb.has_photo(box.id) is True

    # Checking an item out and back: only its location changes.
    hb.attach_photo(item.id, "item.jpg", jpeg(), primary=True)
    (shown,) = [i for i in hb.items_in(box.id) if i.id == item.id]
    data, mime = hb.photo(item.id, shown.image_id)
    assert mime == "image/jpeg" and data[:2] == b"\xff\xd8"
    hb.move_item(item.id, parent.id)
    assert item.id not in {i.id for i in hb.items_in(box.id)}
    (moved,) = hb.items_in(parent.id)
    assert (moved.name, moved.quantity, moved.image_id) == ("Pin vise", 2, shown.image_id)
    assert moved.description.endswith("pin vice")
    hb.move_item(item.id, box.id)
    assert item.id in {i.id for i in hb.items_in(box.id)}


def test_bad_key_is_a_clear_error():
    bad = Homebox(URL, "hb_not_a_real_key")
    with pytest.raises(HomeboxError, match="401"):
        bad.locations()
    bad.close()
