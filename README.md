# homebox-intake

Every container gets a number, a QR label and a searchable list of what's inside.
[Homebox](https://github.com/sysadminsmedia/homebox) is the system of record; this service
is the part in front of it:

- **`/l/NNN`** — the permanent URL printed on every label. It never contains a Homebox ID,
  so labels survive a rebuild or an app change.
- **Capture** — a phone page to shoot a container's contents.
- **Vision** — Claude reads the photos and drafts an item list as JSON.
- **Review** — fix the draft on the phone, approve, and the items land in Homebox.
- **`/place`** — shoot a workbench or shelf that has no label. It goes through the same capture
  and review pages under a stand-in number (900001 and up) that is never printed.
- **`/item`** — add one thing that will never have a label (a bench power supply): photos in,
  one drafted item out, under any Homebox location.
- **`/scan`** — a viewfinder in the page that reads a label's QR code and opens that container
  with the camera ready. It and the in-page "Take photo" viewfinder need intake on https
  (`INTAKE_SECURE_URL`); on plain http the phone's own camera app is used instead.
- **Taking things out** — a label scan of a container with items shows them with a "Take out"
  button each; `/out` lists what is out and when it is due back. See below.
- **`/labels.csv`** — `id,number,url` rows for P-touch database printing.

Deployment is in [deploy/DEPLOY.md](deploy/DEPLOY.md). Not built yet: merge and split on the
review page, and a re-shoot comparison (added / removed / moved).

## What a scan does

| State of label `017` | `GET /l/017` |
| --- | --- |
| No Homebox location named `B017…`, `D017…` or `S017…` | Offers to create it (kind, name, parent) |
| Location exists, no items | Capture page |
| A shoot is in progress | Back to where it was: capture, "reading…", or review |
| Location has items, or items checked out of it | Its page: take things out, put them back, open it in Homebox, shoot more |

A location belongs to a label when its Homebox name starts with the label (`B017 – Riveting`).
Rename the rest freely in Homebox; keep the label prefix.

Re-shooting a container that already has items adds to them: rows whose name matches an
existing item start unticked. A real diff (added / removed / moved) isn't built.

## Taking things out

For things that leave their container for a while and should come back (a trip bag), as
opposed to things that have moved for good, which are simply moved in Homebox.

- **Take out:** scan the container, tap "Take out" on each item. Everything this phone takes
  goes into one basket, across as many containers as it scans. "Done" asks how long (2 hours
  to a week, or any number of hours or days) and optionally what for. That is one checkout
  with one due time. A basket left unfinished for an hour closes itself, due a day later.
- **Where the items are meanwhile:** Homebox does not remember where an item used to be, so
  intake does. The item moves to one Homebox location, "Checked out", and intake keeps its
  home container.
- **Put back:** scan a container and the items that belong in it are at the top with "Put
  back"; or open the checkout from `/out`, which lists what is left by home container.
  "Put something from another container in here" puts an item in the scanned container and
  makes that its home.
- **Reminders:** when a checkout is due, intake POSTs a JSON message to `INTAKE_NAG_WEBHOOK`,
  only between the `INTAKE_NAG_HOURS`, and again every `INTAKE_NAG_REPEAT_HOURS` until
  something happens. `POST /out/{id}/later` with `hours=24` moves the due time; when the last
  item is back, or the due time moves, a `clear` message takes the reminder down.
  [deploy/home-assistant.md](deploy/home-assistant.md) turns these into phone notifications
  with "Put back" and "Later" buttons.
- An item with a quantity (4 clamps) is taken out whole; there is no taking 2 of 4.
- "Add more items to this checkout" on a checkout's page makes this phone's next takes join
  it, for the thing remembered the next morning.

## Layout

| Path | What |
| --- | --- |
| `intake/app.py` | Routes and the approve step |
| `intake/homebox.py` | Homebox API client (v0.27 "entities" API) |
| `intake/vision.py` | Prompt, JSON schema, Claude call, draft validation |
| `intake/segment.py` | Station shots: markers → top-down view → numbered item outlines with sizes in mm |
| `intake/station_layout.json` | Where the mat's four markers sit, in mm (`scripts/make_station_layout.py` writes it) |
| `intake/cutout.py` | Phone photos: snaps the model's item boxes to the item's outline on a plain mat |
| `intake/checkout.py` | Taking things out and putting them back, and the reminder loop |
| `intake/worker.py`, `intake/db.py` | One background worker over a SQLite queue |
| `intake/storage.py` | Originals plus a downsized copy of each photo; cuts each item out of the original |
| `intake/station.py` | Client for the photo station: the "Shoot overhead" button |
| `station/` | The capture service that runs on the station's Raspberry Pi (see `station/README.md`) |
| `deploy/` | Homebox compose, backups, restore test, update script, runbook |
| `scripts/` | Scratch Homebox, a local dev server, the station layout script, and `detect_items.py` (the prototype `segment.py` was ported from) |

## Development

```bash
uv sync
uv run pytest                    # unit tests, fake Homebox and fake model
./scripts/scratch-homebox.sh     # throwaway Homebox 0.27.1 on 127.0.0.1:17745
env $(grep TEST .scratch.env) uv run pytest   # adds the live Homebox client tests
uv run python scripts/dev.py     # http://127.0.0.1:8095 against the scratch Homebox
```

`scripts/dev.py` uses a canned draft instead of the model unless `ANTHROPIC_API_KEY` is set.

## Things worth knowing

- **Photos leave the house.** The vision step sends them to the Claude API. Pull papers and
  anything private out of a container before shooting it.
- **No login.** Intake is LAN-only behind a reverse proxy and anyone on the LAN can use it. It holds a
  Homebox API key and an Anthropic key, so it must not be exposed through the tunnel.
- **Homebox counts field limits in bytes** (name 255, description 1000) and answers 500 past
  them, so the client clips to bytes.
- **Homebox API keys expire after 30 days by default.** Create intake's with a far-off expiry.
- Every item intake writes is tagged `intake:auto`.

## Maintainer's push guard

`.githooks/pre-push` is an opt-in guard for this repo's maintainer: it refuses a push whose
commits carry the wrong identity, private network details, credentials or entries from a local
blocklist. Its docstring has the details. Enable it with `git config core.hooksPath .githooks`.

## License

MIT, see `LICENSE`. `intake/static/jsQR.js` is [jsQR](https://github.com/cozmo/jsQR),
Apache-2.0 (`intake/static/jsQR.LICENSE`). Homebox is a separate project under its own
licence; this service only talks to its API.
