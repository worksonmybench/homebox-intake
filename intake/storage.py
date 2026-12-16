"""Photo files on disk: the untouched original plus one downsized JPEG.

The downsized copy is what the vision step reads and what the review page shows; the
original is what gets attached to the Homebox location.
"""

from __future__ import annotations

import io
import uuid
from pathlib import Path

from PIL import Image, ImageOps, UnidentifiedImageError

ALLOWED_EXT = {".jpg", ".jpeg", ".png", ".webp"}


class BadPhoto(ValueError):
    pass


def downsize(data: bytes, max_edge: int) -> bytes:
    """A JPEG no longer than max_edge on its long side, turned upright per EXIF."""
    try:
        img = Image.open(io.BytesIO(data))
        img = ImageOps.exif_transpose(img)
        img.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        img.convert("RGB").save(out, "JPEG", quality=88)
    except (UnidentifiedImageError, OSError) as e:
        raise BadPhoto("not a readable JPEG, PNG or WebP image") from e
    return out.getvalue()


def crop(data: bytes, box: list[float], max_edge: int = 1600, pad: float = 0.06) -> bytes:
    """Cut `box` ([left, top, right, bottom] as fractions of the upright photo) out of a
    photo, with a little margin, as a JPEG."""
    try:
        img = ImageOps.exif_transpose(Image.open(io.BytesIO(data)))
        w, h = img.size
        x0, y0, x1, y1 = box
        margin = pad * max((x1 - x0) * w, (y1 - y0) * h)
        area = (max(0, int(x0 * w - margin)), max(0, int(y0 * h - margin)),
                min(w, int(x1 * w + margin) + 1), min(h, int(y1 * h + margin) + 1))
        cut = img.crop(area)
        cut.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        cut.convert("RGB").save(out, "JPEG", quality=90)
    except (UnidentifiedImageError, OSError, ValueError) as e:
        raise BadPhoto("could not cut the item out of the photo") from e
    return out.getvalue()


class PhotoStore:
    def __init__(self, root: Path, max_edge: int):
        self.root = root
        self.max_edge = max_edge

    def _dir(self, number: int, job_id: int) -> Path:
        return self.root / f"{number:06d}" / str(job_id)

    def save(self, number: int, job_id: int, filename: str, data: bytes) -> tuple[str, str]:
        """Store an upload; returns (stem, original extension)."""
        ext = Path(filename or "").suffix.lower()
        if ext not in ALLOWED_EXT:
            ext = ".jpg"
        small = downsize(data, self.max_edge)  # also proves the upload is an image
        d = self._dir(number, job_id)
        d.mkdir(parents=True, exist_ok=True)
        stem = uuid.uuid4().hex
        (d / f"{stem}{ext}").write_bytes(data)
        (d / f"{stem}.small.jpg").write_bytes(small)
        return stem, ext

    def original(self, number: int, job_id: int, stem: str, ext: str) -> Path:
        return self._dir(number, job_id) / f"{stem}{ext}"

    def small(self, number: int, job_id: int, stem: str) -> Path:
        return self._dir(number, job_id) / f"{stem}.small.jpg"

    def delete(self, number: int, job_id: int, stem: str, ext: str) -> None:
        for p in (self.original(number, job_id, stem, ext), self.small(number, job_id, stem)):
            p.unlink(missing_ok=True)
