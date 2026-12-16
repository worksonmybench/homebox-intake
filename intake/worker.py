"""The background worker: takes queued jobs, runs the vision step, leaves a draft for review."""

from __future__ import annotations

import logging
import threading

from . import cutout, segment
from .db import DB
from .storage import PhotoStore
from .vision import Draft, Vision, VisionError

log = logging.getLogger("intake.worker")


def tighten_boxes(draft: Draft, images: list[bytes], skip: frozenset[int] = frozenset()) -> None:
    """Snap each item's box to the item in its photo (see cutout.py). In place. `skip` holds
    the positions of items whose box is already exact."""
    for n, image in enumerate(images, start=1):
        items = [item for at, item in enumerate(draft.items)
                 if item.photo == n and item.box and at not in skip]
        if not items:
            continue
        try:
            boxes = cutout.refine(image, [i.box for i in items])
        except Exception:      # a cut-out is a nicety; never fail the job over one
            log.exception("could not tighten boxes for photo %d", n)
            continue
        for item, box in zip(items, boxes):
            item.box = box


INSIDE = 0.5        # a box this full of one outline is a thing inside that outline


def use_regions(draft: Draft, regions: dict[int, list[segment.Region]]) -> frozenset[int]:
    """Give each item the box and size of the station outline the model matched it to.

    `regions` maps a photo number to the outlines found in it. An item the model gave no
    outline goes to the outline that fills most of its box, if one fills at least half.
    An outline holding one item becomes that item's box. One holding several items is a
    group of touching things: those keep the model's own boxes, pulled in to the outline.
    In place; returns the positions of the items whose box is now settled and must not be
    snapped to the mat.
    """
    for item in draft.items:
        if item.region not in {r.number for r in regions.get(item.photo, [])}:
            item.region = 0            # none given, or a number the photo doesn't have
    for item in draft.items:
        if item.region or not item.box:
            continue
        best = max(regions.get(item.photo, []), key=lambda r: r.inside(item.box), default=None)
        if best and best.inside(item.box) >= INSIDE:
            item.region = best.number
    claims: dict[tuple[int, int], int] = {}
    for item in draft.items:
        claims[item.photo, item.region] = claims.get((item.photo, item.region), 0) + 1
    exact = set()
    for at, item in enumerate(draft.items):
        if not item.region:
            continue
        found = next(r for r in regions[item.photo] if r.number == item.region)
        if claims[item.photo, item.region] > 1:
            # Joined or touching things: the model's box says which part is this item.
            # Snapping it to the mat would grow it over the whole group, so it is kept,
            # pulled in to the outline they share.
            if item.box:
                item.box = found.trim(item.box) or item.box
                exact.add(at)
            continue
        item.box = list(found.box)
        size = f"About {found.length_mm:.0f} mm ({found.length_mm / 25.4:.1f} in) long."
        item.notes = f"{item.notes} {size}".strip()
        exact.add(at)
    return frozenset(exact)


class Worker:
    def __init__(self, db: DB, store: PhotoStore, vision: Vision, poll_seconds: float = 2.0,
                 layout: dict | None = None):
        self.db = db
        self.layout = layout           # the station's marker layout; None: no segmentation
        self.store = store
        self.vision = vision
        self.poll_seconds = poll_seconds
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        requeued = self.db.requeue_interrupted()
        if requeued:
            log.info("requeued %d interrupted job(s)", requeued)
        self._thread = threading.Thread(target=self._loop, name="intake-worker", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                worked = self.run_once()
            except Exception:
                log.exception("worker loop error")
                worked = False
            if not worked:
                self._stop.wait(self.poll_seconds)

    def _segment(self, job, photo) -> segment.Segmentation | None:
        """The station's outlines for one photo; None for phone photos and on any failure."""
        if self.layout is None or photo["source"] != "station":
            return None
        try:
            original = self.store.original(job["number"], job["id"], photo["stem"],
                                           photo["orig_ext"]).read_bytes()
            found = segment.segment(original, self.layout, self.store.max_edge)
        except Exception:              # outlines are a help; never fail the job over them
            log.exception("could not segment photo %s of job %s", photo["id"], job["id"])
            return None
        if found is None:
            log.warning("job %s: station photo %s shows fewer than two markers",
                        job["id"], photo["id"])
        else:
            log.info("job %s: station photo %s: %d region(s) from %d marker(s)",
                     job["id"], photo["id"], len(found.regions), found.markers_used)
        return found

    def run_once(self) -> bool:
        """Process one queued job. Returns False when the queue is empty."""
        job = self.db.claim_next()
        if job is None:
            return False
        try:
            photos = self.db.photos(job["id"])
            images = [self.store.small(job["number"], job["id"], p["stem"]).read_bytes()
                      for p in photos]
            if not images:
                raise VisionError("no photos to read")
            shown, regions = list(images), {}
            for n, photo in enumerate(photos, start=1):
                found = self._segment(job, photo)
                if found and found.regions:
                    shown[n - 1], regions[n] = found.annotated, found.regions
            result = self.vision.identify(shown, job["location_name"],
                                          numbered=frozenset(regions))
            exact = use_regions(result.draft, regions)
            tighten_boxes(result.draft, images, skip=exact)
        except VisionError as e:
            log.warning("job %s failed: %s", job["id"], e)
            self.db.set_status(job["id"], "failed", error=str(e), raw_response=e.raw or None)
        except Exception as e:
            log.exception("job %s crashed", job["id"])
            self.db.set_status(job["id"], "failed", error=f"{type(e).__name__}: {e}")
        else:
            self.db.set_status(job["id"], "review", error=None,
                               draft=result.draft.model_dump(), raw_response=result.raw,
                               usage=result.usage, written=[])
            log.info("job %s: %d item(s) drafted", job["id"], len(result.draft.items))
        return True
