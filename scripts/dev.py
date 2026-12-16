"""Run intake locally against the scratch Homebox (scripts/scratch-homebox.sh).

Without ANTHROPIC_API_KEY the vision step is a canned draft, so the pages can be worked on
without spending API credit. With the key set, it calls the real model.

Without INTAKE_STATION_URL the photo station is faked too: "Shoot overhead" returns a plain
green frame the size of the HQ camera's.
"""

import io
import os
import sys
import time
from pathlib import Path

import uvicorn
from PIL import Image

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

from intake.app import create_app  # noqa: E402
from intake.config import Settings  # noqa: E402
from intake.station import Station  # noqa: E402
from intake.vision import ClaudeVision, Draft, VisionResult  # noqa: E402


class CannedVision:
    def describe_own(self, photos, location):
        from intake.vision import DraftItem
        time.sleep(2)
        return DraftItem(name="Bench power supply, Rigol DP832", synonyms=["PSU"], confidence=0.9,
                         notes=f"Canned read of {len(photos)} photo(s).")

    def describe(self, location, name="", cutout=None, closeup=None):
        from intake.vision import DraftItem
        time.sleep(2)
        return DraftItem(name=name or "Pin vise, Starrett 162", synonyms=["canned"], confidence=0.9,
                         notes="Canned notes" + (" from a close-up" if closeup else ""))

    def identify(self, images, location, numbered=frozenset()):
        time.sleep(3)
        draft = Draft.model_validate({"box_label_seen": "", "items": [
            {"name": "Pin vise", "synonyms": ["pin vice", "hand drill"], "qty": 2,
             "confidence": 0.95, "notes": "Starrett 162"},
            {"name": "Cleco fasteners, 1/8 in", "synonyms": ["clecos"], "qty": 24,
             "confidence": 0.9, "notes": "Bag marked '1/8 copper'"},
            {"name": "Unknown bent steel tool", "synonyms": [], "qty": 1, "confidence": 0.3,
             "notes": "About 6 in long, hooked end"},
        ]})
        return VisionResult(draft=draft, raw=draft.model_dump_json(), usage={})


class FakeStation:
    def shoot(self) -> bytes:
        time.sleep(1)
        out = io.BytesIO()
        Image.new("RGB", (4056, 3040), (40, 150, 80)).save(out, "JPEG")
        return out.getvalue()


env = dict(line.split("=", 1) for line in (ROOT / ".scratch.env").read_text().split())
settings = Settings(
    data_dir=ROOT / "data", homebox_url=env["HOMEBOX_TEST_URL"],
    homebox_public_url=env["HOMEBOX_TEST_URL"], homebox_api_key=env["HOMEBOX_TEST_API_KEY"],
    public_url="http://127.0.0.1:8095", vision_model="claude-opus-5-5",
    vision_effort="medium", max_edge=2000, max_upload_mb=50)
station_url = os.environ.get("INTAKE_STATION_URL", "")
print("station:", station_url or "fake (no INTAKE_STATION_URL)")
real = bool(os.environ.get("ANTHROPIC_API_KEY"))
print("vision:", "Claude API" if real else "canned draft (no ANTHROPIC_API_KEY)")
app = create_app(settings, vision=ClaudeVision(settings.vision_model, settings.vision_effort)
                 if real else CannedVision(),
                 station=Station(station_url) if station_url else FakeStation())
uvicorn.run(app, host="127.0.0.1", port=8095)
