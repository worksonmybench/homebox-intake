"""Client for the Homebox API (sysadminsmedia fork, v0.27: locations and items are both
"entities", told apart by an entity type with `isLocation`).

Checked against a live v0.27.1:
- API keys go in `Authorization: Bearer hb_...`.
- `GET /entities` leaves locations out unless asked for by type, so labelled locations are
  found through `GET /entities/tree`.
- A location's items are `GET /entities?parentIds=<id>`.
- Names are capped at 255 bytes and descriptions at 1000 (UTF-8 bytes; over that is a 500).
"""

from __future__ import annotations

from dataclasses import dataclass

import httpx

from . import labels

NAME_MAX = 255
DESCRIPTION_MAX = 1000


class HomeboxError(RuntimeError):
    pass


@dataclass(frozen=True)
class Location:
    id: str
    name: str
    path: tuple[str, ...] = ()  # names of the parents, outermost first

    @property
    def label(self) -> tuple[str, int] | None:
        return labels.parse_name(self.name)

    @property
    def display_path(self) -> str:
        return " → ".join((*self.path, self.name))


@dataclass(frozen=True)
class Item:
    id: str
    name: str
    quantity: float
    description: str = ""
    image_id: str = ""  # its main photo, an attachment id


def clip(text: str, limit: int) -> str:
    """Shorten to Homebox's limit, which it counts in UTF-8 bytes, not characters."""
    text = text.strip()
    if len(text.encode()) <= limit:
        return text
    cut = text.encode()[: limit - len("…".encode())].decode(errors="ignore")
    return cut.rstrip() + "…"


class Homebox:
    def __init__(self, base_url: str, api_key: str, public_url: str | None = None,
                 transport: httpx.BaseTransport | None = None):
        self.public_url = (public_url or base_url).rstrip("/")
        self._http = httpx.Client(
            base_url=base_url.rstrip("/") + "/api/v1",
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=httpx.Timeout(30.0, write=120.0),
            transport=transport,
        )
        self._types: tuple[str, str] | None = None

    def close(self) -> None:
        self._http.close()

    def _request(self, method: str, path: str, **kwargs):
        try:
            r = self._http.request(method, path, **kwargs)
        except httpx.HTTPError as e:
            raise HomeboxError(f"Homebox unreachable: {e}") from e
        if r.status_code >= 400:
            raise HomeboxError(f"Homebox {method} {path} → {r.status_code}: {r.text[:300]}")
        return r.json() if r.content else None

    # --- lookups -------------------------------------------------------------------

    def status(self) -> dict:
        return self._request("GET", "/status")

    def _type_ids(self) -> tuple[str, str]:
        """(location type id, item type id). Homebox creates one of each per group."""
        if self._types is None:
            types = self._request("GET", "/entity-types")
            def pick(is_location: bool, preferred: str) -> str:
                matching = [t for t in types if bool(t.get("isLocation")) is is_location]
                if not matching:
                    raise HomeboxError(f"Homebox has no {preferred.lower()} entity type")
                named = [t for t in matching if t["name"] == preferred]
                return (named or matching)[0]["id"]
            self._types = (pick(True, "Location"), pick(False, "Item"))
        return self._types

    def locations(self) -> list[Location]:
        """Every location, depth first, each with its parent path."""
        out: list[Location] = []

        def walk(nodes: list[dict], path: tuple[str, ...]) -> None:
            for n in sorted(nodes, key=lambda n: n["name"].lower()):
                if n.get("type") != "location":
                    continue
                out.append(Location(id=n["id"], name=n["name"], path=path))
                walk(n.get("children") or [], (*path, n["name"]))

        walk(self._request("GET", "/entities/tree") or [], ())
        return out

    def find_label(self, number: int) -> list[Location]:
        """Locations whose name starts with this label number. More than one is a conflict."""
        return [loc for loc in self.locations() if loc.label and loc.label[1] == number]

    def items_in(self, location_id: str) -> list[Item]:
        data = self._request("GET", "/entities", params={"parentIds": location_id})
        return [
            Item(id=i["id"], name=i["name"], quantity=i.get("quantity") or 0,
                 description=i.get("description") or "", image_id=i.get("imageId") or "")
            for i in data.get("items") or []
        ]

    def location_url(self, location_id: str) -> str:
        return f"{self.public_url}/location/{location_id}"

    def photo(self, entity_id: str, attachment_id: str) -> tuple[bytes, str]:
        """An attachment's bytes and media type. Homebox wants a login for its own photo
        URLs, so intake's pages get item pictures through here."""
        path = f"/entities/{entity_id}/attachments/{attachment_id}"
        try:
            r = self._http.get(path)
        except httpx.HTTPError as e:
            raise HomeboxError(f"Homebox unreachable: {e}") from e
        if r.status_code >= 400:
            raise HomeboxError(f"Homebox GET {path} → {r.status_code}")
        return r.content, r.headers.get("content-type", "image/jpeg")

    # --- writes --------------------------------------------------------------------

    def create_location(self, name: str, parent_id: str | None = None,
                        description: str = "") -> Location:
        body = {"name": clip(name, NAME_MAX), "entityTypeId": self._type_ids()[0],
                "description": clip(description, DESCRIPTION_MAX)}
        if parent_id:
            body["parentId"] = parent_id
        data = self._request("POST", "/entities", json=body)
        return Location(id=data["id"], name=data["name"])

    def create_item(self, name: str, location_id: str, quantity: int = 1,
                    description: str = "", tag_ids: list[str] | None = None) -> Item:
        body = {"name": clip(name, NAME_MAX), "entityTypeId": self._type_ids()[1],
                "parentId": location_id, "quantity": quantity,
                "description": clip(description, DESCRIPTION_MAX), "tagIds": tag_ids or []}
        data = self._request("POST", "/entities", json=body)
        return Item(id=data["id"], name=data["name"], quantity=data.get("quantity") or 0,
                    description=data.get("description") or "")

    def move_item(self, item_id: str, location_id: str) -> None:
        """Put an item under another location. A PATCH with only the parent leaves its
        quantity, description, tags and photos as they were (checked on v0.27.1)."""
        self._request("PATCH", f"/entities/{item_id}",
                      json={"id": item_id, "parentId": location_id})

    def ensure_tag(self, name: str) -> str:
        for tag in self._request("GET", "/tags") or []:
            if tag["name"] == name:
                return tag["id"]
        return self._request("POST", "/tags", json={"name": name})["id"]

    def attach_photo(self, entity_id: str, filename: str, content: bytes,
                     primary: bool = False, mime: str = "image/jpeg") -> None:
        self._request(
            "POST", f"/entities/{entity_id}/attachments",
            files={"file": (filename, content, mime)},
            data={"name": filename, "type": "photo", "primary": "true" if primary else "false"},
        )

    def has_photo(self, entity_id: str) -> bool:
        return bool(self._request("GET", f"/entities/{entity_id}").get("attachments"))
