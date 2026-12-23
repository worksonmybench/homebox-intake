"""homebox-intake: the permanent /l/NNN label URLs, phone capture, review, and the write
to Homebox."""

from __future__ import annotations

from urllib.parse import urlsplit

import csv
import io
import json
import logging
import mimetypes
import re
import shutil
import time
import uuid
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path as FsPath
from typing import Annotated

from fastapi import FastAPI, File, Form, HTTPException, Path, Query, Request, UploadFile
from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse, PlainTextResponse,
                               RedirectResponse, Response)
from fastapi.concurrency import run_in_threadpool
from fastapi.templating import Jinja2Templates

from . import checkout, config, labels, segment
from .db import DB, PLACE_BASE
from .homebox import DESCRIPTION_MAX, Homebox, HomeboxError, Location, clip
from .station import Station, StationError
from .storage import ALLOWED_EXT, BadPhoto, PhotoStore, crop, downsize
from .vision import ClaudeVision, Draft, Vision, VisionError
from .worker import Worker

log = logging.getLogger("intake")
from fastapi.staticfiles import StaticFiles  # noqa: E402

STATIC = FsPath(__file__).parent / "static"
TEMPLATES = Jinja2Templates(directory=FsPath(__file__).parent / "templates")
AUTO_TAG = "intake:auto"
# Rows below this get a "check it" flag. At 0.6 it missed 3 of the 7 rows renamed in the
# first four boxes (they sat at 0.6-0.65); 0.7 would have flagged all 7.
LOW_CONFIDENCE = 0.7
BLANK_ROWS = 1

Number = Annotated[str, Path(pattern=r"^\d{1,6}$")]
# One attempt at adding an item on its own (see the /item routes).
Token = Annotated[str, Path(pattern="^[0-9a-f]{32}$")]


def describe(notes: str, synonyms: list[str]) -> str:
    """Notes and synonyms as one description, so Homebox's text search finds either."""
    parts = [notes.strip()] if notes.strip() else []
    if synonyms:
        parts.append("Also: " + ", ".join(synonyms))
    return clip("\n".join(parts), DESCRIPTION_MAX)


# The size the station measured, as the worker words it in an item's notes.
SIZE_NOTE = re.compile(r"About \d+ mm \([\d.]+ in\) long\.")


def review_rows(draft: dict, existing_names: set[str], photo_ids: list[int]) -> list[dict]:
    """The editable rows for the review page. A draft is either fresh from the model
    (`items`) or already edited and saved by an approve attempt (`rows`).

    `photo_ids` are the job's photos in the order the model saw them; a row's `crop` says
    which photo and where the item is, for its cut-out."""
    if "rows" in draft:
        return draft["rows"]
    rows = []
    for item in Draft.model_validate(draft).items:
        duplicate = item.name.casefold() in existing_names
        located = item.box and 1 <= item.photo <= len(photo_ids)
        rows.append({"name": item.name, "qty": item.qty,
                     "crop": {"photo_id": photo_ids[item.photo - 1], "box": item.box}
                             if located else None,
                     "description": describe(item.notes, item.synonyms),
                     "confidence": item.confidence, "keep": not duplicate,
                     "duplicate": duplicate, "written": False})
    return rows


def started(job) -> bool:
    """True once an approve has written anything from this job to Homebox."""
    draft = json.loads(job["draft"] or "{}")
    return bool(json.loads(job["written"] or "[]")
                or any(r.get("written") for r in draft.get("rows", [])))


def create_app(settings: config.Settings | None = None, homebox: Homebox | None = None,
               vision: Vision | None = None, start_worker: bool = True,
               station: Station | None = None,
               notify: checkout.Notify | None = None) -> FastAPI:
    settings = settings or config.load()
    if station is None and settings.station_url:
        station = Station(settings.station_url)
    hb = homebox or Homebox(settings.homebox_url, settings.homebox_api_key,
                            settings.homebox_public_url)
    db = DB(settings.db_path)
    store = PhotoStore(settings.photo_dir, settings.max_edge)
    layout = segment.load_layout(FsPath(settings.station_layout) if settings.station_layout
                                 else None)
    reader = vision or ClaudeVision(settings.vision_model, settings.vision_effort)
    worker = Worker(db, store, reader, layout=layout)
    if notify is None and settings.nag_webhook:
        notify = checkout.webhook(settings.nag_webhook)
    nagger = checkout.Nagger(db, settings, notify)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if start_worker:
            worker.start()
            nagger.start()
        yield
        worker.stop()
        nagger.stop()

    app = FastAPI(title="homebox-intake", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.state.db, app.state.store, app.state.worker = db, store, worker
    app.state.nagger = nagger

    def page(request: Request, name: str, status_code: int = 200, **ctx) -> HTMLResponse:
        return TEMPLATES.TemplateResponse(request, name, ctx, status_code=status_code)

    def go(path: str) -> RedirectResponse:
        return RedirectResponse(path, status_code=303)

    def find(number: int) -> Location | None:
        """The one location carrying this label, or None. Two is an error worth seeing."""
        if number >= PLACE_BASE:       # a place shot without a label: looked up by id
            wanted = db.place_location(number)
            return next((l for l in hb.locations() if l.id == wanted), None)
        found = hb.find_label(number)
        if len(found) > 1:
            raise HTTPException(409, "Two Homebox locations share label number "
                                f"{labels.pad(number)}: " + "; ".join(l.display_path for l in found)
                                + ". Rename one of them in Homebox.")
        return found[0] if found else None

    def need(number: int) -> Location:
        loc = find(number)
        if loc is None:
            raise HTTPException(404, f"No location has label number {labels.pad(number)} yet.")
        return loc

    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    secure = urlsplit(settings.secure_url) if settings.secure_url else None

    @app.middleware("http")
    async def pages_go_to_the_secure_address(request: Request, call_next):
        """With INTAKE_SECURE_URL set, a page opened on any other address (the http one
        printed on the labels) is sent to the https one: only there may the phone's browser
        hand the page its camera. Photos, health checks and form posts are left alone."""
        path = request.url.path
        host = request.headers.get("host", "").split(":")[0].lower()
        if (secure and request.method == "GET" and host != secure.hostname
                and host not in ("localhost", "127.0.0.1", "testserver")
                and not path.startswith(("/healthz", "/photos", "/static", "/labels.csv"))
                and not path.endswith("/status")):
            query = f"?{request.url.query}" if request.url.query else ""
            return RedirectResponse(f"{settings.secure_url}{path}{query}", status_code=307)
        return await call_next(request)

    @app.middleware("http")
    async def pages_are_never_stale(request: Request, call_next):
        """Pages show a container's state right now. A phone that reloads a tab after the
        camera app pushed it out of memory must ask again, not show the kept copy of the
        "create this container" page for a container that now exists."""
        response = await call_next(request)
        if response.headers.get("content-type", "").startswith("text/html"):
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    @app.exception_handler(HomeboxError)
    async def homebox_down(request: Request, exc: HomeboxError):
        log.error("%s", exc)
        return page(request, "error.html", 502, title="Homebox problem", message=str(exc))

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException):
        if "application/json" in request.headers.get("accept", ""):
            return JSONResponse({"error": exc.detail}, status_code=exc.status_code)
        return page(request, "error.html", exc.status_code, title="Can't do that",
                    message=str(exc.detail))

    # --- home, health, labels -------------------------------------------------------

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request):
        return page(request, "index.html", jobs=db.pending(), pad=labels.pad,
                    out=db.checkouts())

    @app.get("/scan", response_class=HTMLResponse)
    def scan_page(request: Request, look: Annotated[str, Query(pattern="^1?$")] = ""):
        """A viewfinder that reads a label's QR code and opens that container: ready to
        shoot, or with `look=1` on its page, to take things out or put them back."""
        return page(request, "scan.html", look=bool(look))

    @app.get("/go")
    def go_to(n: Annotated[str, Query(pattern=r"^\s*[BDSbds]?\d{1,6}\s*$")]):
        return go(f"/l/{labels.pad(int(n.strip().lstrip('BDSbds')))}")

    @app.get("/labels.csv")
    def labels_csv(start: Annotated[int, Query(alias="from", ge=1)] = 1,
                   to: Annotated[int, Query(ge=1, le=999999)] = 60,
                   kind: Annotated[str, Query(pattern="^[BDSbds]$")] = "B"):
        if to < start:
            raise HTTPException(400, "`to` must not be below `from`")
        if to >= PLACE_BASE:
            raise HTTPException(400, f"Label numbers stop below {PLACE_BASE}.")
        out = io.StringIO()
        w = csv.writer(out, lineterminator="\r\n")
        w.writerow(["id", "number", "url"])
        for n in range(start, to + 1):
            w.writerow([labels.label(kind, n), labels.pad(n),
                        f"{settings.public_url}/l/{labels.pad(n)}"])
        return PlainTextResponse(out.getvalue(), media_type="text/csv", headers={
            "Content-Disposition": f'attachment; filename="labels-{start}-{to}.csv"'})

    # --- one item on its own: no box, no label ----------------------------------------
    #
    # For things that will never sit in a labelled container (a bench power supply, a drill
    # press): photos in, one drafted item out, written under any Homebox location. Each
    # attempt lives in its own folder under data/single until it is written or discarded.

    singles = settings.data_dir / "single"
    def single_dir(token: str) -> FsPath:
        d = singles / token
        if not (d / "state.json").is_file():
            raise HTTPException(404, "That item is gone. Start again from the home page.")
        return d

    def single_photos(d: FsPath) -> list[FsPath]:
        return sorted(p for p in d.iterdir() if p.suffix in ALLOWED_EXT and ".small" not in p.name)

    @app.get("/item", response_class=HTMLResponse)
    def own_item(request: Request):
        # Attempts abandoned days ago are cleared out here; nothing else ever would.
        if singles.is_dir():
            for d in singles.iterdir():
                if d.is_dir() and time.time() - d.stat().st_mtime > 3 * 86400:
                    shutil.rmtree(d, ignore_errors=True)
        return page(request, "item.html", locations=hb.locations(), max_mb=settings.max_upload_mb)

    @app.post("/item", response_class=HTMLResponse)
    async def own_item_read(request: Request, location_id: Annotated[str, Form()],
                            files: Annotated[list[UploadFile], File()]):
        where = next((l for l in hb.locations() if l.id == location_id), None)
        if where is None:
            raise HTTPException(400, "Pick where the item lives first.")
        token = uuid.uuid4().hex
        d = singles / token
        d.mkdir(parents=True)
        small = []
        try:
            for n, f in enumerate(files[:8]):
                data = await f.read()
                if len(data) > settings.max_upload_mb * 1024 * 1024:
                    raise HTTPException(413, f"{f.filename}: over {settings.max_upload_mb} MB")
                ext = FsPath(f.filename or "").suffix.lower()
                ext = ext if ext in ALLOWED_EXT else ".jpg"
                try:
                    small.append(downsize(data, settings.max_edge))
                except BadPhoto as e:
                    raise HTTPException(415, f"{f.filename}: {e}") from e
                (d / f"{n:02d}{ext}").write_bytes(data)
                (d / f"{n:02d}.small.jpg").write_bytes(small[-1])
            if not small:
                raise HTTPException(400, "Take at least one photo of the item.")
            try:
                item = await run_in_threadpool(reader.describe_own, small, where.display_path)
            except VisionError as e:
                log.warning("own item read failed: %s", e)
                raise HTTPException(502, f"Could not read the photos: {e}") from e
        except HTTPException:
            shutil.rmtree(d, ignore_errors=True)
            raise
        (d / "state.json").write_text(json.dumps({"location_id": where.id, "sent": []}))
        return page(request, "item_review.html", token=token, where=where, item=item,
                    description=describe(item.notes, item.synonyms),
                    photos=range(len(small)), low=LOW_CONFIDENCE)

    @app.get("/item/{token}/photo/{n}")
    def own_item_photo(token: Token, n: int):
        path = single_dir(token) / f"{n:02d}.small.jpg"
        if not path.is_file():
            raise HTTPException(404, "No such photo.")
        return FileResponse(path, media_type="image/jpeg")

    @app.post("/item/{token}/discard")
    def own_item_discard(token: Token):
        shutil.rmtree(singles / token, ignore_errors=True)
        return go("/")

    @app.post("/item/{token}/create")
    def own_item_create(token: Token, name: Annotated[str, Form()],
                        qty: Annotated[int, Form(ge=1)] = 1, desc: Annotated[str, Form()] = ""):
        d = single_dir(token)
        if not name.strip():
            raise HTTPException(400, "The item needs a name.")
        state = json.loads((d / "state.json").read_text())
        save = lambda: (d / "state.json").write_text(json.dumps(state))
        # State is saved after every step, so a retry after a Homebox failure creates and
        # attaches nothing twice.
        if "item_id" not in state:
            created = hb.create_item(name.strip(), state["location_id"], qty, desc.strip(),
                                     [hb.ensure_tag(AUTO_TAG)])
            state["item_id"] = created.id
            save()
        for n, path in enumerate(single_photos(d)):
            if path.name in state["sent"]:
                continue
            hb.attach_photo(state["item_id"], f"photo-{n + 1}{path.suffix}", path.read_bytes(),
                            primary=(n == 0),
                            mime=mimetypes.guess_type(path.name)[0] or "image/jpeg")
            state["sent"].append(path.name)
            save()
        shutil.rmtree(d, ignore_errors=True)
        return RedirectResponse(hb.location_url(state["location_id"]), status_code=303)

    # --- a place without a label: a workbench, a lab shelf ------------------------------
    #
    # Same shoot, read and review as a labelled container, entered from the home page
    # instead of a QR code. The place gets a stand-in number (PLACE_BASE and up) and from
    # then on uses the /l/NNN pages.

    @app.get("/place", response_class=HTMLResponse)
    def place(request: Request):
        every = hb.locations()
        return page(request, "place.html", every=every,
                    unlabelled=[l for l in every if not l.label])

    @app.post("/place")
    def place_open(location_id: Annotated[str, Form()] = "",
                   title: Annotated[str, Form(max_length=200)] = "",
                   parent: Annotated[str, Form()] = ""):
        every = hb.locations()
        if title.strip():
            if labels.parse_name(title):
                raise HTTPException(400, "That name starts like a label (B017). Scan or type "
                                         "the label's number instead, or pick another name.")
            if parent and parent not in {l.id for l in every}:
                raise HTTPException(400, "That parent location is not in Homebox.")
            location_id = hb.create_location(title.strip(), parent or None).id
        elif location_id not in {l.id for l in every if not l.label}:
            raise HTTPException(400, "Pick a place, or name a new one.")
        return go(f"/l/{db.place_number(location_id)}/capture")

    box_page = checkout.add_routes(app, settings, db, hb, page, go, need)

    # --- the label URL --------------------------------------------------------------

    @app.get("/l/{nnn}")
    def scan(request: Request, nnn: Number, cam: Annotated[str, Query(pattern="^1?$")] = ""):
        """`cam=1` comes from the scan page: the owner is holding the phone to shoot, so the
        capture page opens its viewfinder at once, also for a container that has items."""
        number = int(nnn)
        opened = "?cam=1" if cam else ""
        job = db.active_job(number)
        if job:
            return go(f"/l/{nnn}/capture{opened}" if job["status"] == "shooting" else f"/l/{nnn}/review")
        loc = find(number)
        if loc is None and number >= PLACE_BASE:
            raise HTTPException(404, "That place is no longer in Homebox.")
        if loc is None:
            return page(request, "create.html", nnn=labels.pad(number), kinds=labels.KINDS,
                        locations=[l for l in hb.locations() if not l.label], cam=cam)
        if not cam and (hb.items_in(loc.id) or db.out_items(home_id=loc.id)):
            return box_page(request, labels.pad(number), loc)
        return go(f"/l/{nnn}/capture{opened}")

    @app.post("/l/{nnn}/create")
    def create(nnn: Number, kind: Annotated[str, Form(pattern="^[BDS]$")],
               title: Annotated[str, Form(max_length=200)] = "",
               parent: Annotated[str, Form()] = "",
               cam: Annotated[str, Form(pattern="^1?$")] = ""):
        number = int(nnn)
        if number >= PLACE_BASE:
            raise HTTPException(404, "Numbers this high are not label numbers.")
        if find(number) is None:
            reshoot = f"{settings.public_url}/l/{labels.pad(number)}/capture"
            hb.create_location(
                labels.location_name(kind, number, title), parent or None,
                f"Label {labels.label(kind, number)}. [Re-shoot this container]({reshoot})")
        return go(f"/l/{nnn}/capture" + ("?cam=1" if cam else ""))

    # --- capture --------------------------------------------------------------------

    @app.get("/l/{nnn}/capture", response_class=HTMLResponse)
    def capture(request: Request, nnn: Number):
        number = int(nnn)
        job = db.active_job(number)
        if job and job["status"] != "shooting":
            return go(f"/l/{nnn}/review")
        loc = need(number)
        return page(request, "capture.html", nnn=nnn, location=loc,
                    photos=db.photos(job["id"]) if job else [],
                    existing=len(hb.items_in(loc.id)), max_mb=settings.max_upload_mb,
                    station=station is not None)

    def shooting_job(number: int):
        """The job new photos go into, opened on the first photo."""
        job = db.active_job(number)
        if job is None:
            loc = need(number)
            return db.open_job(number, loc.id, loc.name)
        if job["status"] != "shooting":
            raise HTTPException(409, "This container's photos are already being processed.")
        return job

    @app.post("/l/{nnn}/photos")
    async def upload(request: Request, nnn: Number,
                     files: Annotated[list[UploadFile], File()]):
        number = int(nnn)
        job = shooting_job(number)
        saved = []
        for f in files:
            data = await f.read()
            if len(data) > settings.max_upload_mb * 1024 * 1024:
                raise HTTPException(413, f"{f.filename}: over {settings.max_upload_mb} MB")
            try:
                stem, ext = store.save(number, job["id"], f.filename or "photo.jpg", data)
            except BadPhoto as e:
                raise HTTPException(415, f"{f.filename}: {e}") from e
            pid = db.add_photo(job["id"], stem, ext, f.filename or "photo.jpg")
            saved.append({"id": pid, "url": f"/photos/{pid}"})
        if "application/json" in request.headers.get("accept", ""):
            return {"photos": saved}
        return go(f"/l/{nnn}/capture")

    @app.post("/l/{nnn}/shoot")
    def shoot(request: Request, nnn: Number):
        """Fire the photo station's overhead camera and file the shot into this job."""
        if station is None:
            raise HTTPException(404, "No photo station is configured.")
        number = int(nnn)
        job = shooting_job(number)
        try:
            data = station.shoot()
            stem, ext = store.save(number, job["id"], "overhead.jpg", data)
        except (StationError, BadPhoto) as e:
            raise HTTPException(502, str(e)) from e
        pid = db.add_photo(job["id"], stem, ext, "overhead.jpg", source="station")
        if "application/json" in request.headers.get("accept", ""):
            reply = {"photos": [{"id": pid, "url": f"/photos/{pid}"}]}
            if layout:
                # All the mat's markers should be in every shot; fewer means the camera or
                # the mat has moved, and the page says so while the layout is still there.
                try:
                    missing = segment.markers_missing(data, layout)
                    reply["markers_expected"] = len(layout["markers"])
                    reply["markers"] = reply["markers_expected"] - len(missing)
                    reply["markers_missing"] = missing
                except Exception:
                    log.exception("could not count markers in photo %s", pid)
            return reply
        return go(f"/l/{nnn}/capture")

    @app.post("/l/{nnn}/photos/{photo_id}/delete")
    def delete_photo(request: Request, nnn: Number, photo_id: int):
        job = db.active_job(int(nnn))
        photo = db.get_photo(photo_id)
        if not job or job["status"] != "shooting" or not photo or photo["job_id"] != job["id"]:
            raise HTTPException(404, "No such photo in the current shoot.")
        store.delete(job["number"], job["id"], photo["stem"], photo["orig_ext"])
        db.delete_photo(photo_id)
        if "application/json" in request.headers.get("accept", ""):
            return {"ok": True}
        return go(f"/l/{nnn}/capture")

    @app.post("/l/{nnn}/done")
    def done_shooting(nnn: Number):
        job = db.active_job(int(nnn))
        if job and job["status"] == "shooting":
            if not db.photos(job["id"]):
                raise HTTPException(400, "Take at least one photo first.")
            db.set_status(job["id"], "queued", expect="shooting")
        return go(f"/l/{nnn}/review")

    @app.get("/photos/{photo_id}")
    def photo(photo_id: int):
        p = db.get_photo(photo_id)
        if not p:
            raise HTTPException(404, "No such photo.")
        return FileResponse(store.small(p["number"], p["job_id"], p["stem"]),
                            media_type="image/jpeg",
                            headers={"Cache-Control": "private, max-age=86400"})

    @app.get("/photos/{photo_id}/crop")
    def photo_crop(photo_id: int,
                   box: Annotated[str, Query(pattern=r"^[0-9.]+(,[0-9.]+){3}$")]):
        """One item cut out of a photo, for the review page."""
        p = db.get_photo(photo_id)
        if not p:
            raise HTTPException(404, "No such photo.")
        try:
            cut = crop(store.small(p["number"], p["job_id"], p["stem"]).read_bytes(),
                       [float(n) for n in box.split(",")], max_edge=600)
        except (BadPhoto, OSError, ValueError) as e:
            raise HTTPException(404, "No cut-out for that area.") from e
        return Response(cut, media_type="image/jpeg",
                        headers={"Cache-Control": "private, max-age=86400"})

    # --- review and approve ---------------------------------------------------------

    @app.get("/l/{nnn}/status")
    def status(nnn: Number):
        job = db.active_job(int(nnn))
        return {"status": job["status"] if job else "none"}

    @app.get("/l/{nnn}/review", response_class=HTMLResponse)
    def review(request: Request, nnn: Number, error: str = ""):
        number = int(nnn)
        job = db.active_job(number)
        if job is None:
            return go(f"/l/{nnn}")
        if job["status"] == "shooting":
            return go(f"/l/{nnn}/capture")
        photos = db.photos(job["id"])
        if job["status"] in ("queued", "processing"):
            return page(request, "working.html", nnn=nnn, job=job, photos=photos)
        if job["status"] == "failed":
            return page(request, "failed.html", nnn=nnn, job=job, photos=photos)

        draft = json.loads(job["draft"])
        existing = hb.items_in(job["location_id"])
        rows = review_rows(draft, {i.name.casefold() for i in existing},
                           [p["id"] for p in photos])
        seen = draft.get("box_label_seen") or ""
        # A place without a label has no number to compare against.
        mismatch = bool(seen) and number < PLACE_BASE and number not in labels.numbers_in(seen)
        return page(request, "review.html", nnn=nnn, job=job, photos=photos, rows=rows,
                    blank=range(len(rows), len(rows) + BLANK_ROWS), existing=existing,
                    seen=seen, mismatch=mismatch, low=LOW_CONFIDENCE, error=error,
                    started=started(job))

    @app.post("/l/{nnn}/rows/{index}/identify")
    async def identify_row(nnn: Number, index: int, name: Annotated[str, Form()] = "",
                           desc: Annotated[str, Form()] = "",
                           closeup: Annotated[UploadFile | None, File()] = None):
        """Re-read one review row: from a name the owner typed, a close-up, or both.

        Returns the row's new name and description; nothing is saved until Approve, except
        the close-up itself, which joins the job's photos."""
        number = int(nnn)
        job = db.active_job(number)
        if job is None or job["status"] != "review":
            raise HTTPException(409, "This container is not being reviewed right now.")
        photos = db.photos(job["id"])
        by_id = {p["id"]: p for p in photos}
        rows = review_rows(json.loads(job["draft"]), set(), [p["id"] for p in photos])
        row = rows[index] if 0 <= index < len(rows) else None
        if row and row.get("written"):
            raise HTTPException(409, "This item is already in Homebox; edit it there.")
        name = name.strip()
        added = None
        close = None
        if closeup is not None and closeup.filename:
            data = await closeup.read()
            if len(data) > settings.max_upload_mb * 1024 * 1024:
                raise HTTPException(413, f"Close-up is over {settings.max_upload_mb} MB")
            try:
                stem, ext = store.save(number, job["id"], closeup.filename, data)
            except BadPhoto as e:
                raise HTTPException(415, str(e)) from e
            added = db.add_photo(job["id"], stem, ext, closeup.filename, source="closeup")
            close = store.small(number, job["id"], stem).read_bytes()
        if not name and close is None:
            raise HTTPException(400, "Type a name or add a close-up first.")
        cut = None
        where = row.get("crop") if row else None
        p = by_id.get(where["photo_id"]) if where else None
        if p:
            try:
                cut = crop(store.original(number, job["id"], p["stem"], p["orig_ext"]).read_bytes(),
                           where["box"], max_edge=1200)
            except (BadPhoto, OSError) as e:
                log.warning("no cut-out to re-read row %d of %s: %s", index, nnn, e)
        try:
            item = await run_in_threadpool(reader.describe, job["location_name"], name, cut, close)
        except VisionError as e:
            log.warning("re-read of row %d of %s failed: %s", index, nnn, e)
            raise HTTPException(502, str(e)) from e
        size = SIZE_NOTE.search(desc)          # measured, not something the model knows
        notes = f"{item.notes} {size.group(0)}".strip() if size else item.notes
        return {"name": item.name, "description": describe(notes, item.synonyms),
                "confidence": item.confidence,
                "closeup": {"id": added, "url": f"/photos/{added}"} if added else None}

    @app.post("/l/{nnn}/retry")
    def retry(nnn: Number):
        job = db.active_job(int(nnn))
        if job and job["status"] == "failed":
            db.set_status(job["id"], "queued", expect="failed", error=None)
        return go(f"/l/{nnn}/review")

    @app.post("/l/{nnn}/reshoot")
    def reshoot(nnn: Number):
        """Back to the capture page with the same photos, to add or remove some."""
        job = db.active_job(int(nnn))
        if job and job["status"] in ("failed", "review") and not started(job):
            db.set_status(job["id"], "shooting", error=None, draft=None)
        return go(f"/l/{nnn}/capture")

    @app.post("/l/{nnn}/discard")
    def discard(nnn: Number):
        job = db.active_job(int(nnn))
        if job and job["status"] != "processing":
            db.set_status(job["id"], "discarded")
        return go("/")

    @app.post("/l/{nnn}/approve")
    async def approve(request: Request, nnn: Number):
        number = int(nnn)
        job = db.active_job(number)
        if job is None or job["status"] != "review":
            return go(f"/l/{nnn}")
        form = await request.form()
        draft = json.loads(job["draft"])
        photos = db.photos(job["id"])
        by_id = {p["id"]: p for p in photos}
        old_rows = draft.get("rows") or review_rows(draft, set(), [p["id"] for p in photos])
        rows = []
        for i in range(min(int(form.get("rows", 0)), 500)):
            old = old_rows[i] if i < len(old_rows) else None
            already = bool(old and old.get("written"))
            name = str(form.get(f"name_{i}", "")).strip()
            if already:
                rows.append(old)  # in Homebox already: edit it there, not here
                continue
            if not name:
                continue
            try:
                qty = max(1, int(form.get(f"qty_{i}") or 1))
            except ValueError:
                qty = 1
            # Close-ups taken for this row on the review page (ids of this job's photos).
            closeups = [int(n) for n in str(form.get(f"closeups_{i}", "")).split(",")
                        if n.isdigit() and int(n) in by_id and by_id[int(n)]["source"] == "closeup"]
            rows.append({"name": name, "qty": qty,
                         "description": str(form.get(f"desc_{i}", "")).strip(),
                         "confidence": old["confidence"] if old else 1.0,
                         "crop": old.get("crop") if old else None,
                         "closeups": closeups or (old or {}).get("closeups", []),
                         "keep": f"keep_{i}" in form, "duplicate": False, "written": False})
        # Save the edits before writing, and again after each row: if Homebox fails
        # halfway, the retry shows what was typed and creates nothing twice.
        seen = draft.get("box_label_seen", "")
        sent_photos = set(json.loads(job["written"] or "[]"))

        def save() -> None:
            db.set_status(job["id"], "review", draft={"rows": rows, "box_label_seen": seen},
                          written=sorted(sent_photos))

        save()
        try:
            tag = hb.ensure_tag(AUTO_TAG)
            for row in rows:
                if not row["keep"]:
                    continue
                if not row["written"]:
                    item = hb.create_item(row["name"], job["location_id"], row["qty"],
                                          row["description"], [tag])
                    row["written"], row["item_id"] = True, item.id
                    save()
                # The item's own picture: its cut-out from the original photo.
                where = row.get("crop")
                p = by_id.get(where["photo_id"]) if where else None
                if p and row.get("item_id") and not row.get("cropped"):
                    path = store.original(number, job["id"], p["stem"], p["orig_ext"])
                    try:
                        cut = crop(path.read_bytes(), where["box"])
                    except (BadPhoto, OSError) as e:
                        log.warning("no cut-out for %r: %s", row["name"], e)
                    else:
                        hb.attach_photo(row["item_id"], "item.jpg", cut, primary=True)
                    row["cropped"] = True
                    save()
                # Its close-ups, after the cut-out so the cut-out stays the main picture.
                for pid in row.get("closeups", []):
                    c = by_id.get(pid)
                    if c is None or not row.get("item_id") or pid in sent_photos:
                        continue
                    path = store.original(number, job["id"], c["stem"], c["orig_ext"])
                    hb.attach_photo(row["item_id"], f"closeup-{pid}{c['orig_ext']}",
                                    path.read_bytes(), primary=not where,
                                    mime=mimetypes.guess_type(path.name)[0] or "image/jpeg")
                    sent_photos.add(pid)
                    save()
            primary = not hb.has_photo(job["location_id"])
            label = labels.parse_name(job["location_name"]) or ("B", number)
            stem = (labels.label(*label) if number < PLACE_BASE else
                    re.sub(r"[^A-Za-z0-9]+", "-", job["location_name"]).strip("-") or "place")
            for n, p in enumerate(photos, start=1):
                if p["id"] in sent_photos:
                    continue
                path = store.original(number, job["id"], p["stem"], p["orig_ext"])
                hb.attach_photo(
                    job["location_id"],
                    f"{stem}-{date.today().isoformat()}-{n}{p['orig_ext']}",
                    path.read_bytes(), primary=primary,
                    mime=mimetypes.guess_type(path.name)[0] or "image/jpeg")
                primary = False
                sent_photos.add(p["id"])
                save()
        except HomeboxError as e:
            log.error("approve %s: %s", nnn, e)
            return go(f"/l/{nnn}/review?error=1")
        db.set_status(job["id"], "done")
        return RedirectResponse(hb.location_url(job["location_id"]), status_code=303)

    return app
