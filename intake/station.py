"""Client for the photo station's capture service (station/capture_server.py on the Pi).

Intake calls the Pi; the Pi never calls intake and knows nothing about boxes.
"""

from __future__ import annotations

import httpx


class StationError(RuntimeError):
    pass


class Station:
    def __init__(self, base_url: str, transport: httpx.BaseTransport | None = None):
        self._http = httpx.Client(base_url=base_url.rstrip("/"),
                                  timeout=httpx.Timeout(30.0, connect=5.0),
                                  transport=transport)

    def shoot(self) -> bytes:
        """Take one overhead photo and return the full-resolution JPEG."""
        try:
            r = self._http.post("/shoot")
        except httpx.HTTPError as e:
            raise StationError(f"Photo station unreachable: {e}") from e
        if r.status_code != 200:
            raise StationError(f"Photo station error {r.status_code}: {r.text[:200]}")
        if not r.headers.get("content-type", "").startswith("image/jpeg") or not r.content:
            raise StationError("Photo station did not return a JPEG.")
        return r.content
