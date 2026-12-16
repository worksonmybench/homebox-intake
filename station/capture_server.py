#!/usr/bin/env python3
"""Photo station capture service. Runs on the Raspberry Pi 5 with the HQ camera.

Intake calls this; it never calls intake, knows nothing about boxes and holds no keys.

    POST /shoot        take a photo, reply with the full-resolution JPEG
    GET  /preview.jpg  the same shot, for a browser, while framing and tuning
    GET  /healthz      {"ok": true, "locked": ..., "controls": ..., "last": ...}

Exposure and white balance are locked from the environment so every shot matches (the
station's lights are fixed). Until all four values are set the camera runs on auto and
/healthz reports what auto chose in "last": copy those numbers into the env file.

    STATION_PORT          8096
    STATION_EXPOSURE_US   exposure time in microseconds
    STATION_GAIN          analogue gain, e.g. 1.0
    STATION_AWB_RED       red colour gain
    STATION_AWB_BLUE      blue colour gain
    STATION_JPEG_QUALITY  95

Uses only the standard library plus picamera2 (apt: python3-picamera2).
"""

from __future__ import annotations

import io
import json
import logging
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

log = logging.getLogger("station")


def locked_controls(env) -> dict | None:
    """The fixed exposure and white balance, or None if any of the four is missing."""
    keys = ("STATION_EXPOSURE_US", "STATION_GAIN", "STATION_AWB_RED", "STATION_AWB_BLUE")
    if not all(env.get(k) for k in keys):
        return None
    return {"AeEnable": False, "AwbEnable": False,
            "ExposureTime": int(env["STATION_EXPOSURE_US"]),
            "AnalogueGain": float(env["STATION_GAIN"]),
            "ColourGains": (float(env["STATION_AWB_RED"]), float(env["STATION_AWB_BLUE"]))}


class PiCamera:
    """The HQ camera, opened once and kept running so a shot takes about a second."""

    def __init__(self, controls: dict | None, quality: int):
        from picamera2 import Picamera2  # only exists on the Pi

        self.controls = controls
        self.cam = Picamera2()
        self.cam.configure(self.cam.create_still_configuration(
            main={"size": self.cam.sensor_resolution}))
        self.cam.options["quality"] = quality
        if controls:
            self.cam.set_controls(controls)
        self.cam.start()

    def shoot(self) -> tuple[bytes, dict]:
        out = io.BytesIO()
        meta = self.cam.capture_file(out, format="jpeg") or {}
        keep = ("ExposureTime", "AnalogueGain", "ColourGains", "Lux", "ColourTemperature")
        return out.getvalue(), {k: meta[k] for k in keep if k in meta}


def make_server(camera, port: int, host: str = "0.0.0.0") -> ThreadingHTTPServer:
    lock = threading.Lock()   # one shot at a time
    last: dict = {}

    class Handler(BaseHTTPRequestHandler):
        def _send(self, status: int, ctype: str, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, obj: dict) -> None:
            self._send(status, "application/json", json.dumps(obj).encode())

        def _shoot(self) -> None:
            try:
                with lock:
                    data, meta = camera.shoot()
                    last.clear()
                    last.update(meta)
            except Exception as e:
                log.exception("capture failed")
                self._json(500, {"error": f"capture failed: {type(e).__name__}: {e}"})
                return
            self._send(200, "image/jpeg", data)

        def do_POST(self):
            # Drain any body so the connection stays usable.
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            if self.path == "/shoot":
                self._shoot()
            else:
                self._json(404, {"error": "not found"})

        def do_GET(self):
            if self.path == "/healthz":
                self._json(200, {"ok": True, "locked": camera.controls is not None,
                                 "controls": camera.controls, "last": last})
            elif self.path.split("?")[0] == "/preview.jpg":
                self._shoot()
            else:
                self._json(404, {"error": "not found"})

        def log_message(self, fmt, *args):
            log.info("%s %s", self.address_string(), fmt % args)

    return ThreadingHTTPServer((host, port), Handler)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    controls = locked_controls(os.environ)
    if controls is None:
        log.warning("exposure and white balance are on AUTO: set the four STATION_ lock "
                    "values (read them from /healthz after a test shot)")
    camera = PiCamera(controls, int(os.environ.get("STATION_JPEG_QUALITY", "95")))
    port = int(os.environ.get("STATION_PORT", "8096"))
    log.info("listening on :%d", port)
    make_server(camera, port).serve_forever()


if __name__ == "__main__":
    main()
