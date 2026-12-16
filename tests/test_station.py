"""The photo station: the Pi's capture service and intake's "Shoot overhead" route."""

from __future__ import annotations

import importlib.util
import threading
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from intake.app import create_app
from intake.db import DB
from intake.station import Station, StationError

from .conftest import jpeg

spec = importlib.util.spec_from_file_location(
    "capture_server", Path(__file__).parent.parent / "station" / "capture_server.py")
capture_server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(capture_server)


class FakeCamera:
    controls = None

    def __init__(self):
        self.shots = 0
        self.fail = False

    def shoot(self):
        if self.fail:
            raise RuntimeError("camera unplugged")
        self.shots += 1
        return jpeg(1200, 900), {"ExposureTime": 8000, "AnalogueGain": 1.0}


@pytest.fixture
def pi():
    """The real capture server on a free local port, with a fake camera."""
    camera = FakeCamera()
    server = capture_server.make_server(camera, 0, "127.0.0.1")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield camera, f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


@pytest.fixture
def station_client(settings, hb, vision, pi):
    app = create_app(settings, hb, vision, start_worker=False, station=Station(pi[1]))
    with TestClient(app, follow_redirects=False) as c:
        yield c


def test_locked_controls_need_all_four_values():
    env = {"STATION_EXPOSURE_US": "8000", "STATION_GAIN": "1.0", "STATION_AWB_RED": "2.1"}
    assert capture_server.locked_controls(env) is None
    env["STATION_AWB_BLUE"] = "1.6"
    assert capture_server.locked_controls(env) == {
        "AeEnable": False, "AwbEnable": False, "ExposureTime": 8000,
        "AnalogueGain": 1.0, "ColourGains": (2.1, 1.6)}


def test_pi_service_shoots_and_reports(pi):
    camera, url = pi
    assert Station(url).shoot()[:2] == b"\xff\xd8"
    assert httpx.get(url + "/preview.jpg").headers["content-type"] == "image/jpeg"
    health = httpx.get(url + "/healthz").json()
    assert health["ok"] and health["locked"] is False
    assert health["last"]["ExposureTime"] == 8000
    assert camera.shots == 2
    assert httpx.get(url + "/nope").status_code == 404


def test_pi_service_capture_failure_is_a_station_error(pi):
    camera, url = pi
    camera.fail = True
    with pytest.raises(StationError, match="camera unplugged"):
        Station(url).shoot()


def test_station_unreachable():
    with pytest.raises(StationError, match="unreachable"):
        Station("http://127.0.0.1:9").shoot()


def test_shoot_overhead_files_the_photo_into_the_job(station_client, settings, box, pi):
    page = station_client.get("/l/017/capture").text
    assert 'id="shoot"' in page
    r = station_client.post("/l/017/shoot", headers={"Accept": "application/json"})
    assert r.status_code == 200
    pid = r.json()["photos"][0]["id"]
    assert station_client.get(f"/photos/{pid}").headers["content-type"] == "image/jpeg"
    station_client.post("/l/017/photos", files={"files": ("a.jpg", jpeg(), "image/jpeg")})
    db = DB(settings.db_path)
    photos = db.photos(db.active_job(17)["id"])
    assert [p["source"] for p in photos] == ["station", "phone"]
    assert station_client.post("/l/017/done").status_code == 303


def test_shoot_failure_is_reported_not_stored(station_client, settings, box, pi):
    pi[0].fail = True
    r = station_client.post("/l/017/shoot", headers={"Accept": "application/json"})
    assert r.status_code == 502 and "camera unplugged" in r.json()["error"]
    db = DB(settings.db_path)
    assert db.photos(db.active_job(17)["id"]) == []


def test_no_station_configured(client, box):
    assert 'id="shoot"' not in client.get("/l/017/capture").text
    assert client.post("/l/017/shoot").status_code == 404


def test_old_database_gains_the_source_column(tmp_path):
    import sqlite3
    path = tmp_path / "intake.db"
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE photos (id INTEGER PRIMARY KEY, job_id INTEGER NOT NULL, "
              "stem TEXT NOT NULL, orig_ext TEXT NOT NULL, orig_name TEXT NOT NULL, "
              "created_at TEXT NOT NULL)")
    c.execute("INSERT INTO photos VALUES (1, 1, 's', '.jpg', 'a.jpg', 't')")
    c.commit(); c.close()
    db = DB(path)
    with db.conn() as c:
        assert c.execute("SELECT source FROM photos").fetchone()["source"] == "phone"
