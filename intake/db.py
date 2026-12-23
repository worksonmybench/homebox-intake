"""Intake's own SQLite: the work queue and the photo index. Homebox stays the system of
record; this only holds jobs on their way there."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

# shooting → queued → processing → review → done, with failed as a retryable side exit.
ACTIVE = ("shooting", "queued", "processing", "review", "failed")

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id            INTEGER PRIMARY KEY,
    number        INTEGER NOT NULL,
    location_id   TEXT NOT NULL,
    location_name TEXT NOT NULL,
    status        TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    error         TEXT,
    draft         TEXT,   -- JSON: the validated draft shown for review
    raw_response  TEXT,   -- the model's reply as received, for debugging
    usage         TEXT,   -- JSON: token counts for the vision call
    written       TEXT    -- JSON: review rows already written to Homebox (approve retries)
);
CREATE INDEX IF NOT EXISTS jobs_number ON jobs(number, status);
CREATE TABLE IF NOT EXISTS photos (
    id         INTEGER PRIMARY KEY,
    job_id     INTEGER NOT NULL REFERENCES jobs(id),
    stem       TEXT NOT NULL,     -- file name without extension, under photos/<number>/<job>/
    orig_ext   TEXT NOT NULL,
    orig_name  TEXT NOT NULL,
    created_at TEXT NOT NULL,
    source     TEXT NOT NULL DEFAULT 'phone'   -- 'phone' or 'station' (the overhead camera)
);
-- Homebox locations that are shot without a printed label (a workbench, a lab shelf). Each
-- gets a number from PLACE_BASE up, so it can use the same /l/NNN pages as a labelled one.
CREATE TABLE IF NOT EXISTS places (
    number      INTEGER PRIMARY KEY,
    location_id TEXT NOT NULL UNIQUE
);
-- Things taken out of their containers for a while. A checkout is one armful (a trip bag):
-- one due time and one reminder, however many containers its items came from.
-- open (a basket still being filled) → out → returned.
CREATE TABLE IF NOT EXISTS checkouts (
    id            INTEGER PRIMARY KEY,
    title         TEXT NOT NULL DEFAULT '',
    status        TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,   -- last item added: an untouched basket closes itself
    due_at        TEXT,            -- when it should be back; "later" moves it
    nag_at        TEXT,            -- when the next reminder goes out
    nagged        INTEGER NOT NULL DEFAULT 0,  -- a reminder may still be showing on the phone
    clear_pending INTEGER NOT NULL DEFAULT 0   -- that reminder is to be taken down
);
CREATE TABLE IF NOT EXISTS checkout_items (
    id          INTEGER PRIMARY KEY,
    checkout_id INTEGER NOT NULL REFERENCES checkouts(id),
    item_id     TEXT NOT NULL,     -- Homebox ids and names, as they were when taken
    item_name   TEXT NOT NULL,
    image_id    TEXT NOT NULL DEFAULT '',
    home_id     TEXT NOT NULL,     -- Homebox forgets where an item was; this is where
    home_name   TEXT NOT NULL,
    taken_at    TEXT NOT NULL,
    returned_at TEXT,
    returned_to TEXT
);
CREATE INDEX IF NOT EXISTS checkout_items_out ON checkout_items(returned_at, home_id);
"""

# Numbers from here up are never printed on a label.
PLACE_BASE = 900001


def stamp(t: datetime) -> str:
    return t.astimezone(timezone.utc).isoformat(timespec="seconds")


def now() -> str:
    return stamp(datetime.now(timezone.utc))


class DB:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.conn() as c:
            c.executescript(SCHEMA)
            # Databases from before the photo station have no source column.
            if "source" not in {r["name"] for r in c.execute("PRAGMA table_info(photos)")}:
                c.execute("ALTER TABLE photos ADD COLUMN source TEXT NOT NULL DEFAULT 'phone'")

    @contextmanager
    def conn(self):
        c = sqlite3.connect(self.path, timeout=30)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA foreign_keys=ON")
        try:
            with c:
                yield c
        finally:
            c.close()

    # --- jobs ----------------------------------------------------------------------

    def place_number(self, location_id: str) -> int:
        """The stand-in number for an unlabelled location, allotted on first use."""
        with self.conn() as c:
            row = c.execute("SELECT number FROM places WHERE location_id=?",
                            (location_id,)).fetchone()
            if row:
                return row["number"]
            top = c.execute("SELECT MAX(number) AS n FROM places").fetchone()["n"]
            number = max(PLACE_BASE, (top or 0) + 1)
            c.execute("INSERT INTO places (number, location_id) VALUES (?,?)",
                      (number, location_id))
            return number

    def place_location(self, number: int) -> str | None:
        with self.conn() as c:
            row = c.execute("SELECT location_id FROM places WHERE number=?", (number,)).fetchone()
            return row["location_id"] if row else None

    def active_job(self, number: int) -> sqlite3.Row | None:
        marks = ",".join("?" * len(ACTIVE))
        with self.conn() as c:
            return c.execute(
                f"SELECT * FROM jobs WHERE number=? AND status IN ({marks}) "
                "ORDER BY id DESC LIMIT 1", (number, *ACTIVE)).fetchone()

    def get_job(self, job_id: int) -> sqlite3.Row | None:
        with self.conn() as c:
            return c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()

    def open_job(self, number: int, location_id: str, location_name: str) -> sqlite3.Row:
        """The job photos are being added to, created on first use."""
        job = self.active_job(number)
        if job and job["status"] == "shooting":
            return job
        if job:
            raise ValueError(f"job {job['id']} for {number} is already {job['status']}")
        t = now()
        with self.conn() as c:
            cur = c.execute(
                "INSERT INTO jobs (number, location_id, location_name, status, created_at, "
                "updated_at) VALUES (?,?,?,?,?,?)",
                (number, location_id, location_name, "shooting", t, t))
            job_id = cur.lastrowid
        return self.get_job(job_id)

    def set_status(self, job_id: int, status: str, *, expect: str | None = None,
                   **fields) -> bool:
        """Move a job to a new status; with `expect`, only from that status."""
        cols = {"status": status, "updated_at": now(), **fields}
        for key in ("draft", "usage", "written"):
            if key in cols and cols[key] is not None and not isinstance(cols[key], str):
                cols[key] = json.dumps(cols[key])
        sql = f"UPDATE jobs SET {', '.join(f'{k}=?' for k in cols)} WHERE id=?"
        args = [*cols.values(), job_id]
        if expect:
            sql += " AND status=?"
            args.append(expect)
        with self.conn() as c:
            return c.execute(sql, args).rowcount == 1

    def claim_next(self) -> sqlite3.Row | None:
        """Take the oldest queued job for processing."""
        with self.conn() as c:
            row = c.execute(
                "SELECT id FROM jobs WHERE status='queued' ORDER BY id LIMIT 1").fetchone()
        if row and self.set_status(row["id"], "processing", expect="queued"):
            return self.get_job(row["id"])
        return None

    def requeue_interrupted(self) -> int:
        """Jobs left mid-flight by a restart go back in the queue."""
        with self.conn() as c:
            return c.execute("UPDATE jobs SET status='queued', updated_at=? "
                             "WHERE status='processing'", (now(),)).rowcount

    def pending(self) -> list[sqlite3.Row]:
        marks = ",".join("?" * len(ACTIVE))
        with self.conn() as c:
            return c.execute(f"SELECT * FROM jobs WHERE status IN ({marks}) ORDER BY id",
                             ACTIVE).fetchall()

    # --- photos --------------------------------------------------------------------

    def add_photo(self, job_id: int, stem: str, orig_ext: str, orig_name: str,
                  source: str = "phone") -> int:
        with self.conn() as c:
            return c.execute(
                "INSERT INTO photos (job_id, stem, orig_ext, orig_name, created_at, source) "
                "VALUES (?,?,?,?,?,?)",
                (job_id, stem, orig_ext, orig_name, now(), source)).lastrowid

    def photos(self, job_id: int) -> list[sqlite3.Row]:
        with self.conn() as c:
            return c.execute("SELECT * FROM photos WHERE job_id=? ORDER BY id",
                             (job_id,)).fetchall()

    def get_photo(self, photo_id: int) -> sqlite3.Row | None:
        with self.conn() as c:
            return c.execute(
                "SELECT p.*, j.number FROM photos p JOIN jobs j ON j.id=p.job_id "
                "WHERE p.id=?", (photo_id,)).fetchone()

    def delete_photo(self, photo_id: int) -> None:
        with self.conn() as c:
            c.execute("DELETE FROM photos WHERE id=?", (photo_id,))

    # --- checkouts -----------------------------------------------------------------
    #
    # Times are passed in by the caller (already stamped), so tests can move the clock.

    def checkout(self, checkout_id: int) -> sqlite3.Row | None:
        with self.conn() as c:
            return c.execute("SELECT * FROM checkouts WHERE id=?", (checkout_id,)).fetchone()

    def new_checkout(self) -> int:
        t = now()
        with self.conn() as c:
            return c.execute("INSERT INTO checkouts (status, created_at, updated_at) "
                             "VALUES ('open',?,?)", (t, t)).lastrowid

    def take(self, checkout_id: int, item_id: str, item_name: str, image_id: str,
             home_id: str, home_name: str) -> int:
        t = now()
        with self.conn() as c:
            c.execute("UPDATE checkouts SET updated_at=? WHERE id=?", (t, checkout_id))
            return c.execute(
                "INSERT INTO checkout_items (checkout_id, item_id, item_name, image_id, "
                "home_id, home_name, taken_at) VALUES (?,?,?,?,?,?,?)",
                (checkout_id, item_id, item_name, image_id, home_id, home_name, t)).lastrowid

    def untake(self, row_id: int) -> None:
        """Forget a take that never reached Homebox, and its basket if that was all it held."""
        with self.conn() as c:
            c.execute("DELETE FROM checkout_items WHERE id=?", (row_id,))
            c.execute("DELETE FROM checkouts WHERE status='open' AND id NOT IN "
                      "(SELECT checkout_id FROM checkout_items)")

    def out_item(self, row_id: int) -> sqlite3.Row | None:
        with self.conn() as c:
            return c.execute("SELECT * FROM checkout_items WHERE id=?", (row_id,)).fetchone()

    def out_items(self, checkout_id: int | None = None, home_id: str | None = None,
                  item_id: str | None = None) -> list[sqlite3.Row]:
        """Items not back yet, each with its checkout's title, status and due time."""
        sql = ("SELECT i.*, k.title, k.status, k.due_at FROM checkout_items i "
               "JOIN checkouts k ON k.id=i.checkout_id WHERE i.returned_at IS NULL")
        args: list = []
        for column, value in (("i.checkout_id", checkout_id), ("i.home_id", home_id),
                              ("i.item_id", item_id)):
            if value is not None:
                sql += f" AND {column}=?"
                args.append(value)
        with self.conn() as c:
            return c.execute(sql + " ORDER BY i.home_name, i.item_name", args).fetchall()

    def back_items(self, checkout_id: int) -> list[sqlite3.Row]:
        with self.conn() as c:
            return c.execute("SELECT * FROM checkout_items WHERE checkout_id=? AND "
                             "returned_at IS NOT NULL ORDER BY returned_at", (checkout_id,)).fetchall()

    def return_item(self, row_id: int, to_name: str) -> None:
        """Mark one item back. The last one closes its checkout and takes the reminder down."""
        with self.conn() as c:
            row = c.execute("SELECT checkout_id FROM checkout_items WHERE id=? AND "
                            "returned_at IS NULL", (row_id,)).fetchone()
            if row is None:
                return
            c.execute("UPDATE checkout_items SET returned_at=?, returned_to=? WHERE id=?",
                      (now(), to_name, row_id))
            left = c.execute("SELECT COUNT(*) AS n FROM checkout_items WHERE checkout_id=? "
                             "AND returned_at IS NULL", (row["checkout_id"],)).fetchone()["n"]
            if left == 0:
                c.execute("UPDATE checkouts SET status='returned', clear_pending=nagged, "
                          "nagged=0 WHERE id=?", (row["checkout_id"],))

    def close_basket(self, checkout_id: int, title: str, due_at: str) -> bool:
        """A basket becomes a checkout with a due time. False if it was not an open basket."""
        with self.conn() as c:
            return c.execute("UPDATE checkouts SET status='out', title=?, due_at=?, nag_at=? "
                             "WHERE id=? AND status='open'",
                             (title, due_at, due_at, checkout_id)).rowcount == 1

    def retitle(self, checkout_id: int, title: str) -> None:
        with self.conn() as c:
            c.execute("UPDATE checkouts SET title=? WHERE id=?", (title, checkout_id))

    def snooze(self, checkout_id: int, until: str) -> bool:
        with self.conn() as c:
            return c.execute("UPDATE checkouts SET due_at=?, nag_at=?, clear_pending=nagged, "
                             "nagged=0 WHERE id=? AND status='out'",
                             (until, until, checkout_id)).rowcount == 1

    def checkouts(self) -> list[sqlite3.Row]:
        """Baskets and checkouts with something still out, soonest due first."""
        with self.conn() as c:
            return c.execute(
                "SELECT k.*, COUNT(i.id) AS left FROM checkouts k JOIN checkout_items i "
                "ON i.checkout_id=k.id AND i.returned_at IS NULL "
                "WHERE k.status IN ('open','out') GROUP BY k.id "
                "ORDER BY k.status='open' DESC, k.due_at").fetchall()

    def stale_baskets(self, before: str) -> list[sqlite3.Row]:
        with self.conn() as c:
            return c.execute("SELECT * FROM checkouts WHERE status='open' AND updated_at<?",
                             (before,)).fetchall()

    def due(self, at: str) -> list[sqlite3.Row]:
        with self.conn() as c:
            return c.execute("SELECT * FROM checkouts WHERE status='out' AND nag_at<=? "
                             "ORDER BY nag_at", (at,)).fetchall()

    def nagged(self, checkout_id: int, next_at: str) -> None:
        with self.conn() as c:
            c.execute("UPDATE checkouts SET nagged=1, clear_pending=0, nag_at=? WHERE id=?",
                      (next_at, checkout_id))

    def to_clear(self) -> list[sqlite3.Row]:
        with self.conn() as c:
            return c.execute("SELECT * FROM checkouts WHERE clear_pending=1").fetchall()

    def cleared(self, checkout_id: int) -> None:
        with self.conn() as c:
            c.execute("UPDATE checkouts SET clear_pending=0 WHERE id=?", (checkout_id,))
