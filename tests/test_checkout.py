"""Taking things out of their containers for a while, the reminders, and putting them back."""

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from intake import checkout, labels
from intake.app import create_app
from intake.db import stamp

NOON = datetime(2026, 6, 1, 12, 0).astimezone()      # inside the default 9-21 reminder hours


@pytest.fixture
def sent():
    return []


@pytest.fixture
def app(settings, hb, vision, sent):
    return create_app(settings, hb, vision, start_worker=False, notify=sent.append)


@pytest.fixture
def other(hb):
    return hb.create_location(labels.location_name("B", 47, "Game Controllers"))


def take(client, hb, box, name, nnn="017"):
    item = hb.create_item(name, box.id)
    r = client.post(f"/l/{nnn}/take", data={"item_id": item.id})
    assert r.headers["location"] == f"/l/{nnn}"
    return item


def finish(client, checkout_id=1, **form):
    r = client.post(f"/out/{checkout_id}/done", data={"length": "1d"} | form)
    assert r.headers["location"] == f"/out/{checkout_id}"


def age(app, checkout_id, **back):
    """Move a checkout's times into the past, as if that long had gone by."""
    with app.state.db.conn() as c:
        for column, delta in back.items():
            c.execute(f"UPDATE checkouts SET {column}=? WHERE id=?",
                      (stamp(NOON - delta), checkout_id))


def test_one_basket_spans_containers_and_remembers_each_home(client, app, hb, box, other):
    vise = take(client, hb, box, "Pin vise")
    pad = take(client, hb, other, "Controller", "047")
    # Homebox shows both as checked out, not in the boxes they left.
    assert hb.where(vise.id) == hb.where(pad.id) == "Checked out"
    assert hb.items_in(box.id) == []
    rows = app.state.db.out_items(checkout_id=1)
    assert {(r["item_name"], r["home_name"]) for r in rows} == {
        ("Pin vise", box.name), ("Controller", other.name)}
    assert "Taking out" in client.get("/l/047").text and "2 items" in client.get("/l/047").text

    finish(client, title="Trip bag", length="3d")
    k = app.state.db.checkout(1)
    assert k["status"] == "out" and k["title"] == "Trip bag"
    due = datetime.fromisoformat(k["due_at"]) - datetime.now(timezone.utc)
    assert timedelta(days=2, hours=23) < due <= timedelta(days=3)
    # The basket is finished: the next thing taken starts a new checkout.
    take(client, hb, box, "Rivet set")
    assert app.state.db.out_items(checkout_id=2)


def test_a_scan_shows_what_is_out_and_puts_it_back(client, app, hb, box):
    vise = take(client, hb, box, "Pin vise")
    finish(client, title="Bench job")
    page = client.get("/l/017")        # the box is empty in Homebox, but not a capture page
    assert page.status_code == 200 and "Out of this container" in page.text
    assert "Bench job" in page.text and "Put back" in page.text

    r = client.post("/out/items/1/back", data={"next": "/l/017"})
    assert r.headers["location"] == "/l/017"
    assert hb.where(vise.id) == box.name
    assert app.state.db.checkout(1)["status"] == "returned"
    client.post("/out/items/1/back")                 # a second tap changes nothing
    assert hb.where(vise.id) == box.name


def test_putting_it_in_another_container_makes_that_its_home(client, app, hb, box, other):
    vise = take(client, hb, box, "Pin vise")
    finish(client)
    hb.create_item("Controller", other.id)
    assert "Put here" in client.get("/l/047").text
    client.post("/out/items/1/back", data={"to": "047", "next": "/l/047"})
    assert hb.where(vise.id) == other.name
    assert app.state.db.out_item(1)["returned_to"] == other.name


def test_untaking_and_stale_pages(client, app, hb, box):
    vise = take(client, hb, box, "Pin vise")
    # The same item again (a double tap on a kept page) is not taken twice.
    client.post("/l/017/take", data={"item_id": vise.id})
    assert len(app.state.db.out_items()) == 1
    # Put straight back before finishing: nothing is left to remind about.
    client.post("/out/items/1/back", data={"next": "/l/017"})
    assert app.state.db.checkouts() == []
    # A redirect target outside intake is ignored.
    take(client, hb, box, "Rivet set")
    r = client.post("/out/items/2/back", data={"next": "//evil.example"})
    assert r.headers["location"].startswith("/out/")


def test_a_failed_move_records_nothing(client, app, hb, box):
    item = hb.create_item("Pin vise", box.id)
    hb.fail_moves = True
    assert client.post("/l/017/take", data={"item_id": item.id}).status_code == 502
    assert app.state.db.out_items() == [] and hb.where(item.id) == box.name
    age(app, 1, updated_at=timedelta(hours=2))          # no empty basket is left to close
    app.state.nagger.tick(NOON)
    assert app.state.db.stale_baskets(stamp(NOON)) == []
    hb.fail_moves = False
    client.post("/l/017/take", data={"item_id": item.id})
    (row,) = app.state.db.out_items()
    hb.fail_moves = True
    assert client.post(f"/out/items/{row['id']}/back").status_code == 502
    assert len(app.state.db.out_items()) == 1          # still out, to try again


def test_reminder_when_due_repeats_and_clears(client, app, hb, box, other, sent):
    take(client, hb, box, "Pin vise")
    take(client, hb, other, "Controller", "047")
    finish(client, title="Trip bag")
    nagger = app.state.nagger
    nagger.tick(NOON)
    assert sent == []                                   # not due yet
    age(app, 1, due_at=timedelta(hours=1), nag_at=timedelta(hours=1))
    nagger.tick(NOON)
    (due,) = sent
    assert due["event"] == "due" and due["tag"] == "checkout_1" and due["count"] == 2
    assert due["message"] == "2 things still out: Trip bag (from B017, B047)"
    assert due["url"] == "http://inv.example.test/out/1"
    nagger.tick(NOON + timedelta(hours=23))
    assert len(sent) == 1                               # unanswered: quiet for a day
    nagger.tick(NOON + timedelta(hours=24))
    assert len(sent) == 2

    # One back: the next reminder counts what is left. All back: the reminder is cleared.
    client.post("/out/items/1/back")
    nagger.tick(NOON + timedelta(hours=48))
    assert sent[-1]["count"] == 1 and sent[-1]["boxes"] == ["B047"]
    client.post("/out/items/2/back")
    nagger.tick(NOON + timedelta(hours=49))
    assert sent[-1] == {"event": "clear", "id": 1, "tag": "checkout_1"}
    nagger.tick(NOON + timedelta(hours=96))
    assert len(sent) == 4


def test_later_moves_the_reminder(client, app, hb, box, sent):
    take(client, hb, box, "Pin vise")
    finish(client)
    age(app, 1, due_at=timedelta(hours=1), nag_at=timedelta(hours=1))
    app.state.nagger.tick(NOON)
    assert len(sent) == 1
    # What the phone's "Later" button does, through Home Assistant.
    r = client.post("/out/1/later", data={"hours": "24"}, headers={"Accept": "application/json"})
    assert r.json()["ok"] is True
    due = datetime.fromisoformat(app.state.db.checkout(1)["due_at"]) - datetime.now(timezone.utc)
    assert timedelta(hours=23) < due <= timedelta(hours=24)
    now = datetime.now().astimezone().replace(hour=12)
    app.state.nagger.tick(now)
    assert [m["event"] for m in sent] == ["due", "clear"]   # the old one comes down
    app.state.nagger.tick(now + timedelta(hours=12))
    assert len(sent) == 2
    assert client.post("/out/1/later", data={"hours": "0"}).status_code == 422
    assert client.post("/out/9/later", data={"hours": "1"}).status_code == 404


def test_reminders_wait_for_daytime_and_survive_a_failed_send(settings, hb, vision, box):
    calls = []

    def flaky(body):
        calls.append(body)
        if len(calls) == 1:
            raise RuntimeError("Home Assistant is down")

    app = create_app(settings, hb, vision, start_worker=False, notify=flaky)
    with TestClient(app, follow_redirects=False) as client:
        take(client, hb, box, "Pin vise")
        finish(client)
        age(app, 1, due_at=timedelta(days=1), nag_at=timedelta(days=1))
        night = NOON.replace(hour=23)
        app.state.nagger.tick(night)
        app.state.nagger.tick(night.replace(hour=8) + timedelta(days=1))
        assert calls == []                              # 9-21 only
        morning = night.replace(hour=9) + timedelta(days=1)
        app.state.nagger.tick(morning)                  # fails
        app.state.nagger.tick(morning)                  # tried again at the next pass
        app.state.nagger.tick(morning)
        assert len(calls) == 2


def test_a_forgotten_basket_closes_itself_with_a_day(client, app, hb, box, sent):
    take(client, hb, box, "Pin vise")
    age(app, 1, updated_at=timedelta(minutes=30))
    app.state.nagger.tick(NOON)
    assert app.state.db.checkout(1)["status"] == "open"
    age(app, 1, updated_at=timedelta(hours=2))
    app.state.nagger.tick(NOON)
    k = app.state.db.checkout(1)
    assert k["status"] == "out"
    assert datetime.fromisoformat(k["due_at"]) == NOON - timedelta(hours=2) + timedelta(days=1)
    assert sent == []


def test_adding_to_a_checkout_later(client, app, hb, box, other):
    take(client, hb, box, "Pin vise")
    finish(client, title="Trip bag")
    r = client.post("/out/1/add")
    assert r.headers["location"] == "/scan?look=1"
    take(client, hb, other, "Controller", "047")
    assert len(app.state.db.out_items(checkout_id=1)) == 2
    assert "Adding to Trip bag" in client.get("/l/047").text
    client.post("/out/1/done")                          # stop adding; the due time stays
    assert app.state.db.checkout(1)["title"] == "Trip bag"
    take(client, hb, box, "Rivet set")
    assert len(app.state.db.out_items(checkout_id=2)) == 1


def test_pages(client, app, hb, box):
    assert "Everything is in its box" in client.get("/out").text
    item = hb.create_item("Pin vise", box.id)
    assert "Take out" in client.get("/l/017").text
    client.post("/l/017/take", data={"item_id": item.id})
    assert "How long?" in client.get("/out/1").text
    assert client.post("/out/1/done", data={"length": "custom", "number": "0"}).status_code == 400
    finish(client, length="custom", number="36", unit="hours", title="Bench job")
    assert "Later: 1 week" in client.get("/out/1").text
    assert "Bench job" in client.get("/out").text and "1 thing out" in client.get("/").text
    age(app, 1, due_at=timedelta(days=400))
    assert "Overdue since" in client.get("/out").text
    assert "location.href = '/l/' + m[1];" in client.get("/scan?look=1").text
    assert "?cam=1" in client.get("/scan").text
    assert client.get("/out/7").status_code == 404
    assert client.get(f"/hb/photo/{'a' * 8}-0000/aaaaaaaa-0000").content == b"JPEG"
    assert client.get(f"/hb/photo/{'a' * 8}-0000/bbbbbbbb-0000").status_code == 404


def test_due_times_and_wording():
    morning = datetime(2026, 6, 1, 10, 0).astimezone()
    assert checkout.due_after("tonight", 0, "", morning) == morning.replace(hour=20)
    late = morning.replace(hour=19, minute=50)
    assert checkout.due_after("tonight", 0, "", late) == late + timedelta(hours=2)
    assert checkout.due_after("custom", 2, "days", morning) == morning + timedelta(days=2)
    assert checkout.when(stamp(morning.replace(hour=20)), morning) == "today 20:00"
    assert checkout.when(stamp(morning + timedelta(days=1)), morning) == "tomorrow 10:00"
    assert checkout.short("B012 – Riveting") == "B012" and checkout.short("Garage") == "Garage"
