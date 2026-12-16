"""Settings, read once from the environment."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    # Where intake reaches the Homebox API, and where a browser reaches Homebox.
    homebox_url: str
    homebox_public_url: str
    homebox_api_key: str
    # The name printed on labels. Permanent: changing it orphans every printed QR code.
    public_url: str
    vision_model: str
    vision_effort: str
    max_edge: int
    max_upload_mb: int
    # The photo station's capture service on the Pi. Empty: no "Shoot overhead" button.
    station_url: str = ""
    secure_url: str = ""      # the https address pages are sent to; empty: stay where they are
    # Marker layout for the station's mat. Empty: the one shipped in intake/station_layout.json.
    station_layout: str = ""

    @property
    def db_path(self) -> Path:
        return self.data_dir / "intake.db"

    @property
    def photo_dir(self) -> Path:
        return self.data_dir / "photos"


def load() -> Settings:
    env = os.environ
    homebox_url = env.get("HOMEBOX_URL", "http://homebox.example.test").rstrip("/")
    return Settings(
        data_dir=Path(env.get("INTAKE_DATA_DIR", "/data")),
        homebox_url=homebox_url,
        homebox_public_url=env.get("HOMEBOX_PUBLIC_URL", homebox_url).rstrip("/"),
        homebox_api_key=env.get("HOMEBOX_API_KEY", ""),
        public_url=env.get("INTAKE_PUBLIC_URL", "http://inv.example.test").rstrip("/"),
        vision_model=env.get("INTAKE_VISION_MODEL", "claude-opus-5-5"),
        vision_effort=env.get("INTAKE_VISION_EFFORT", "medium"),
        max_edge=int(env.get("INTAKE_MAX_EDGE", "2000")),
        max_upload_mb=int(env.get("INTAKE_MAX_UPLOAD_MB", "50")),
        station_url=env.get("INTAKE_STATION_URL", "").rstrip("/"),
        station_layout=env.get("INTAKE_STATION_LAYOUT", ""),
        secure_url=env.get("INTAKE_SECURE_URL", "").rstrip("/"),
    )
