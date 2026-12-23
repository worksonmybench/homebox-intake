from __future__ import annotations

import io
import itertools
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

sys.path.insert(0, str(Path(__file__).parent.parent))

from intake import labels  # noqa: E402
from intake.app import create_app  # noqa: E402
from intake.config import Settings  # noqa: E402
from intake.homebox import HomeboxError, Item, Location  # noqa: E402
from intake.vision import Draft, VisionError, VisionResult  # noqa: E402


class FakeHomebox:
    """In-memory stand-in with the same surface as intake.homebox.Homebox."""

    public_url = "http://homebox.test"

    def __init__(self):
        self._ids = (f"id-{n}" for n in itertools.count(1))
        self.locs: dict[str, Location] = {}
        self.items: dict[str, list[Item]] = {}
        self.item_tags: dict[str, list[str]] = {}
        self.tags: dict[str, str] = {}
        self.photos: dict[str, list[tuple[str, bytes, bool, str]]] = {}
        self.fail_on_item: str | None = None
        self.fail_moves = False

    def locations(self):
        return list(self.locs.values())

    def find_label(self, number):
        return [l for l in self.locs.values() if l.label and l.label[1] == number]

    def items_in(self, location_id):
        return list(self.items.get(location_id, []))

    def location_url(self, location_id):
        return f"{self.public_url}/location/{location_id}"

    def create_location(self, name, parent_id=None, description=""):
        path = ()
        if parent_id:
            parent = self.locs[parent_id]
            path = (*parent.path, parent.name)
        loc = Location(id=next(self._ids), name=name, path=path)
        self.locs[loc.id] = loc
        self.descriptions = getattr(self, "descriptions", {}) | {loc.id: description}
        return loc

    def create_item(self, name, location_id, quantity=1, description="", tag_ids=None):
        if name == self.fail_on_item:
            raise HomeboxError("boom")
        item = Item(id=next(self._ids), name=name, quantity=quantity, description=description)
        self.items.setdefault(location_id, []).append(item)
        self.item_tags[item.id] = tag_ids or []
        return item

    def move_item(self, item_id, location_id):
        if self.fail_moves:
            raise HomeboxError("boom")
        if location_id not in self.locs:
            raise HomeboxError("no such location")
        for held in self.items.values():
            for item in list(held):
                if item.id == item_id:
                    held.remove(item)
                    self.items.setdefault(location_id, []).append(item)
                    return
        raise HomeboxError("no such item")

    def where(self, item_id):
        """The name of the location an item is in."""
        return next(self.locs[loc].name for loc, held in self.items.items()
                    if any(i.id == item_id for i in held))

    def photo(self, entity_id, attachment_id):
        if attachment_id != "aaaaaaaa-0000":
            raise HomeboxError("no such attachment")
        return b"JPEG", "image/jpeg"

    def ensure_tag(self, name):
        return self.tags.setdefault(name, f"tag-{name}")

    def attach_photo(self, entity_id, filename, content, primary=False, mime="image/jpeg"):
        self.photos.setdefault(entity_id, []).append((filename, content, primary, mime))

    def has_photo(self, entity_id):
        return bool(self.photos.get(entity_id))


class FakeVision:
    def __init__(self):
        self.draft = {"items": [], "box_label_seen": ""}
        self.error: VisionError | None = None
        self.calls: list[tuple[int, str]] = []
        self.described: list[dict] = []
        self.owned: list[dict] = []
        self.item = {"name": "Model's name", "synonyms": ["other name"], "notes": "From the model."}

    def identify(self, images, location, numbered=frozenset()):
        self.calls.append((len(images), location))
        self.images, self.numbered = images, numbered
        if self.error:
            raise self.error
        return VisionResult(draft=Draft.model_validate(self.draft), raw="RAW",
                            usage={"input_tokens": 1, "output_tokens": 1})


    def describe(self, location, name="", cutout=None, closeup=None):
        from intake.vision import DraftItem
        self.described.append({"location": location, "name": name, "cutout": cutout,
                               "closeup": closeup})
        if self.error:
            raise self.error
        item = DraftItem.model_validate(self.item)
        if name:
            item.name = name
        return item


    def describe_own(self, photos, location):
        from intake.vision import DraftItem
        self.owned.append({"photos": photos, "location": location})
        if self.error:
            raise self.error
        return DraftItem.model_validate(self.item)


def jpeg(width=800, height=600, color=(20, 140, 70)) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (width, height), color).save(out, "JPEG")
    return out.getvalue()


@pytest.fixture
def hb():
    return FakeHomebox()


@pytest.fixture
def vision():
    return FakeVision()


@pytest.fixture
def settings(tmp_path):
    return Settings(data_dir=tmp_path, homebox_url="http://homebox.test",
                    homebox_public_url="http://homebox.test", homebox_api_key="k",
                    public_url="http://inv.example.test", vision_model="m", vision_effort="medium",
                    max_edge=400, max_upload_mb=1)


@pytest.fixture
def app(settings, hb, vision):
    return create_app(settings, hb, vision, start_worker=False)


@pytest.fixture
def client(app):
    with TestClient(app, follow_redirects=False) as c:
        yield c


@pytest.fixture
def box(hb):
    """An empty labelled box, B017."""
    return hb.create_location(labels.location_name("B", 17, "Riveting"))
