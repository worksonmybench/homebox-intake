"""The label scheme: one number sequence, printed with a kind letter.

The number is the real ID. The letter (B box, D drawer, S shelf) is a reading aid, so a
box that becomes a drawer insert keeps its number and its QR code.
"""

from __future__ import annotations

import re

KINDS = {"B": "Box", "D": "Drawer", "S": "Shelf"}

# A labelled Homebox location is named like "B017 – Riveting" or just "B017".
_NAME = re.compile(r"^\s*([BDS])0*(\d{1,6})(?!\d)", re.IGNORECASE)


def pad(number: int) -> str:
    return f"{number:03d}"


def label(kind: str, number: int) -> str:
    return f"{kind.upper()}{pad(number)}"


def parse_name(name: str) -> tuple[str, int] | None:
    """Return (kind, number) when a location name starts with a label."""
    m = _NAME.match(name)
    return (m.group(1).upper(), int(m.group(2))) if m else None


def location_name(kind: str, number: int, title: str) -> str:
    title = title.strip()
    return f"{label(kind, number)} – {title}" if title else label(kind, number)


def numbers_in(text: str) -> set[int]:
    """Every label-like number in free text (what the model read off a box)."""
    return {int(n) for n in re.findall(r"(?<!\d)(\d{1,6})(?!\d)", text or "")}
