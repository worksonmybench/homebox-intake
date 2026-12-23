"""Checking things out of their containers for a while, and the reminders to put them back.

Homebox forgets where an item used to be, so intake remembers: a checked-out item is moved
to one "Checked out" location in Homebox, and its home container is kept here. A checkout is
one armful (a trip bag) with one due time, whatever containers its items came from. While a
phone is still filling one it is a basket, held by a cookie on that phone.
"""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta
from typing import Annotated, Callable

import httpx
from fastapi import FastAPI, Form, HTTPException, Path, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from . import config, labels
from .db import DB, stamp
from .homebox import Homebox, HomeboxError, Location

log = logging.getLogger("intake.checkout")

COOKIE = "basket"
BASKET_IDLE = timedelta(hours=1)      # an untouched basket closes itself after this
DEFAULT_OUT = timedelta(days=1)       # ...and is due this long after its last item
TONIGHT = 20                          # "Tonight" means 20:00 local time
LENGTHS = {"2h": timedelta(hours=2), "1d": timedelta(days=1), "3d": timedelta(days=3),
           "1w": timedelta(weeks=1)}
MAX_HOURS = 24 * 366

Notify = Callable[[dict], None]
Number = Annotated[str, Path(pattern=r"^\d{1,6}$")]
HomeboxId = Annotated[str, Path(pattern=r"^[0-9a-fA-F-]{8,40}$")]


def local(iso: str) -> datetime:
    return datetime.fromisoformat(iso).astimezone()


def when(iso: str | None, now: datetime | None = None) -> str:
    """A due time as the owner would say it: "today 20:00", "Tue 29 Dec 09:00"."""
    if not iso:
        return ""
    t, today = local(iso), (now or datetime.now()).astimezone().date()
    day = {0: "today", 1: "tomorrow", -1: "yesterday"}.get((t.date() - today).days)
    return f"{day or t.strftime('%a %-d %b')} {t:%H:%M}"


def short(home_name: str) -> str:
    """A container as a reminder names it: its label if it has one (B012), else its name."""
    label = labels.parse_name(home_name)
    return labels.label(*label) if label else home_name


def due_after(choice: str, number: float, unit: str, now: datetime) -> datetime:
    """The due time for a choice on the "how long" form."""
    if choice == "tonight":
        tonight = now.astimezone().replace(hour=TONIGHT, minute=0, second=0, microsecond=0)
        return tonight if tonight > now + timedelta(minutes=30) else now + timedelta(hours=2)
    if choice in LENGTHS:
        return now + LENGTHS[choice]
    if choice == "custom" and unit in ("hours", "days") and number > 0:
        hours = number * (24 if unit == "days" else 1)
        if hours <= MAX_HOURS:
            return now + timedelta(hours=hours)
    raise HTTPException(400, "Pick how long it will be out.")


def summary(db: DB, checkout, base_url: str) -> dict:
    """What a reminder says about a checkout. Also the JSON body sent to the webhook."""
    rows = db.out_items(checkout_id=checkout["id"])
    boxes = sorted({short(r["home_name"]) for r in rows})
    count = len(rows)
    message = f"{count} thing{'s' if count != 1 else ''} still out"
    if checkout["title"]:
        message += f": {checkout['title']}"
    elif count <= 3:
        message += ": " + ", ".join(r["item_name"] for r in rows)
    return {"id": checkout["id"], "tag": f"checkout_{checkout['id']}",
            "title": checkout["title"], "count": count, "boxes": boxes,
            "items": [r["item_name"] for r in rows],
            "message": f"{message} (from {', '.join(boxes)})" if boxes else message,
            "due": checkout["due_at"], "url": f"{base_url}/out/{checkout['id']}"}


def webhook(url: str) -> Notify:
    def send(body: dict) -> None:
        httpx.post(url, json=body, timeout=10).raise_for_status()
    return send


class Nagger:
    """Closes forgotten baskets and sends the reminders. One pass is `tick`; the thread only
    calls it every half minute."""

    def __init__(self, db: DB, settings: config.Settings, notify: Notify | None):
        self.db, self.settings, self.notify = db, settings, notify
        self.base_url = settings.secure_url or settings.public_url
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="nagger", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        while not self._stop.wait(30):
            try:
                self.tick()
            except Exception:
                log.exception("reminder pass failed")

    def awake(self, now: datetime) -> bool:
        start, end = self.settings.nag_hours
        return start <= now.astimezone().hour < end

    def tick(self, now: datetime | None = None) -> None:
        now = now or datetime.now().astimezone()
        for basket in self.db.stale_baskets(stamp(now - BASKET_IDLE)):
            due = datetime.fromisoformat(basket["updated_at"]) + DEFAULT_OUT
            self.db.close_basket(basket["id"], "", stamp(due))
        if self.notify is None:
            return
        # A failed send changes nothing, so the next pass tries again.
        for checkout in self.db.to_clear():
            if self._send({"event": "clear", "id": checkout["id"],
                           "tag": f"checkout_{checkout['id']}"}):
                self.db.cleared(checkout["id"])
        if not self.awake(now):
            return
        for checkout in self.db.due(stamp(now)):
            if self._send({"event": "due"} | summary(self.db, checkout, self.base_url)):
                again = now + timedelta(hours=self.settings.nag_repeat_hours)
                self.db.nagged(checkout["id"], stamp(again))

    def _send(self, body: dict) -> bool:
        try:
            self.notify(body)
            return True
        except Exception as e:
            log.warning("reminder for checkout %s not sent: %s", body["id"], e)
            return False


def add_routes(app: FastAPI, settings: config.Settings, db: DB, hb: Homebox, page, go,
               need: Callable[[int], Location]):
    """Adds the checkout pages. Returns the page a label scan shows for a container that
    has items in it or out of it."""

    def basket(request: Request):
        """The checkout this phone is adding to, if any."""
        value = request.cookies.get(COOKIE, "")
        found = db.checkout(int(value)) if value.isdigit() else None
        return found if found and found["status"] in ("open", "out") else None

    def keep(response: Response, checkout_id: int) -> Response:
        response.set_cookie(COOKIE, str(checkout_id), httponly=True, samesite="lax",
                            max_age=int(BASKET_IDLE.total_seconds()))
        return response

    def banner(request: Request) -> dict | None:
        b = basket(request)
        if b is None:
            return None
        return {"id": b["id"], "title": b["title"], "adding": b["status"] == "out",
                "count": len(db.out_items(checkout_id=b["id"]))}

    def out_location() -> str:
        """The Homebox location checked-out items sit under, made on first use."""
        name = settings.out_location
        for loc in hb.locations():
            if loc.name == name and not loc.path:
                return loc.id
        return hb.create_location(
            name, None, "Things taken out of their containers for a while. Intake puts "
                        f"them here and moves them back: {settings.public_url}/out").id

    def back_to(request_next: str, fallback: str) -> RedirectResponse:
        ok = request_next.startswith("/") and not request_next.startswith("//")
        return go(request_next if ok else fallback)

    def need_checkout(checkout_id: int):
        found = db.checkout(checkout_id)
        if found is None:
            raise HTTPException(404, "No such checkout.")
        return found

    # --- the container's page: take things out, put them back --------------------------

    def box_page(request: Request, nnn: str, loc: Location) -> HTMLResponse:
        mine = db.out_items(home_id=loc.id)
        elsewhere = [r for r in db.out_items() if r["home_id"] != loc.id and r["status"] == "out"]
        return page(request, "box.html", nnn=nnn, location=loc, items=hb.items_in(loc.id),
                    mine=mine, elsewhere=elsewhere, basket=banner(request),
                    homebox_url=hb.location_url(loc.id), when=when, short=short)

    @app.post("/l/{nnn}/take")
    def take(request: Request, nnn: Number, item_id: Annotated[str, Form()]):
        loc = need(int(nnn))
        item = next((i for i in hb.items_in(loc.id) if i.id == item_id), None)
        if item is None or db.out_items(item_id=item_id):
            return go(f"/l/{nnn}")       # a second tap, or a page from before it moved
        into = basket(request)
        checkout_id = into["id"] if into else db.new_checkout()
        row = db.take(checkout_id, item.id, item.name, item.image_id, loc.id, loc.name)
        try:
            hb.move_item(item.id, out_location())
        except HomeboxError:
            db.untake(row)
            raise
        return keep(go(f"/l/{nnn}"), checkout_id)

    @app.post("/out/items/{row_id}/back")
    def put_back(row_id: int, to: Annotated[str, Form(pattern=r"^\d{0,6}$")] = "",
                 next: Annotated[str, Form()] = ""):
        """Back into its home container, or with `to` (a label number) into that one, which
        is then its home."""
        row = db.out_item(row_id)
        if row is None:
            raise HTTPException(404, "No such checked-out item.")
        if row["returned_at"] is None:
            where = need(int(to)) if to else None
            hb.move_item(row["item_id"], where.id if where else row["home_id"])
            db.return_item(row_id, where.name if where else row["home_name"])
        return back_to(next, f"/out/{row['checkout_id']}")

    @app.get("/hb/photo/{item_id}/{image_id}")
    def item_photo(item_id: HomeboxId, image_id: HomeboxId):
        try:
            data, mime = hb.photo(item_id, image_id)
        except HomeboxError as e:
            raise HTTPException(404, "No such photo.") from e
        return Response(data, media_type=mime if mime.startswith("image/") else "image/jpeg",
                        headers={"Cache-Control": "private, max-age=86400"})

    # --- what is out ------------------------------------------------------------------

    @app.get("/out", response_class=HTMLResponse)
    def out_list(request: Request):
        now = stamp(datetime.now().astimezone())
        checkouts = db.checkouts()
        return page(request, "out.html", checkouts=checkouts, now=now, when=when,
                    items={k["id"]: db.out_items(checkout_id=k["id"]) for k in checkouts})

    @app.get("/out/{checkout_id}", response_class=HTMLResponse)
    def out_one(request: Request, checkout_id: int):
        checkout = need_checkout(checkout_id)
        rows = db.out_items(checkout_id=checkout_id)
        homes: dict[str, list] = {}
        for r in rows:
            homes.setdefault(r["home_name"], []).append(r)
        current = basket(request)
        return page(request, "checkout.html", k=checkout, homes=homes, left=len(rows),
                    back=db.back_items(checkout_id), when=when,
                    adding=bool(current and current["id"] == checkout_id),
                    overdue=bool(checkout["due_at"]) and checkout["status"] == "out"
                            and checkout["due_at"] <= stamp(datetime.now().astimezone()))

    @app.post("/out/{checkout_id}/done")
    def done(checkout_id: int, length: Annotated[str, Form()] = "",
             number: Annotated[float, Form()] = 0, unit: Annotated[str, Form()] = "days",
             title: Annotated[str, Form(max_length=80)] = ""):
        """Finish a basket: name it and say when it is due. For a checkout that was only
        having items added, this just stops adding."""
        checkout = need_checkout(checkout_id)
        if checkout["status"] == "open":
            now = datetime.now().astimezone()
            db.close_basket(checkout_id, title.strip(), stamp(due_after(length, number, unit, now)))
        response = go(f"/out/{checkout_id}")
        response.delete_cookie(COOKIE)
        return response

    @app.post("/out/{checkout_id}/add")
    def add_more(checkout_id: int):
        """Things taken on this phone in the next hour join this checkout."""
        if need_checkout(checkout_id)["status"] not in ("open", "out"):
            raise HTTPException(409, "Everything from that checkout is already back.")
        return keep(go("/scan?look=1"), checkout_id)

    @app.post("/out/{checkout_id}/later")
    def later(request: Request, checkout_id: int,
              hours: Annotated[float, Form(gt=0, le=MAX_HOURS)]):
        """Not yet: move the due time and the reminder. The phone's "Later" buttons post
        here too (through Home Assistant), so it answers JSON when asked to."""
        need_checkout(checkout_id)
        until = stamp(datetime.now().astimezone() + timedelta(hours=hours))
        moved = db.snooze(checkout_id, until)
        if "application/json" in request.headers.get("accept", ""):
            return {"ok": moved, "due": until if moved else None}
        return go(f"/out/{checkout_id}")

    @app.post("/out/{checkout_id}/title")
    def retitle(checkout_id: int, title: Annotated[str, Form(max_length=80)] = ""):
        need_checkout(checkout_id)
        db.retitle(checkout_id, title.strip())
        return go(f"/out/{checkout_id}")

    return box_page

