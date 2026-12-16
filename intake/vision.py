"""The vision step: photos of one container in, a draft item list out.

The model reads whole photos. A shot from the photo station arrives with the items the
station found already outlined and numbered (see segment.py); the model then says which
outline each entry is, so names and cut-outs can't drift apart.
"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from typing import Protocol

import anthropic
from pydantic import BaseModel, Field, ValidationError, field_validator


class DraftItem(BaseModel):
    name: str
    synonyms: list[str] = Field(default_factory=list)
    qty: int = 1
    confidence: float = 0.5
    notes: str = ""
    # Where the item is, so it can be cut out: the photo (1 = first; 0 = not given) and
    # [left, top, right, bottom] as fractions of that photo. Empty when there is no usable box.
    photo: int = 0
    box: list[float] = Field(default_factory=list)
    # On a station shot: the number of the outline around the item (0 = none).
    region: int = 0

    @field_validator("name", "notes")
    @classmethod
    def _strip(cls, v: str) -> str:
        return v.strip()

    @field_validator("synonyms")
    @classmethod
    def _clean(cls, v: list[str]) -> list[str]:
        return [s.strip() for s in v if s.strip()]

    @field_validator("qty")
    @classmethod
    def _at_least_one(cls, v: int) -> int:
        return max(1, v)

    @field_validator("photo", "region")
    @classmethod
    def _not_negative(cls, v: int) -> int:
        return max(0, v)

    @field_validator("box")
    @classmethod
    def _usable(cls, v: list[float]) -> list[float]:
        if len(v) != 4:
            return []
        x0, y0, x1, y1 = (min(1.0, max(0.0, n)) for n in v)
        # A box with no area (or left/right swapped) is no use for a cut-out.
        return [x0, y0, x1, y1] if x1 - x0 >= 0.01 and y1 - y0 >= 0.01 else []

    @field_validator("confidence")
    @classmethod
    def _unit(cls, v: float) -> float:
        return min(1.0, max(0.0, v))


class Draft(BaseModel):
    items: list[DraftItem]
    box_label_seen: str = ""

    @field_validator("items")
    @classmethod
    def _named(cls, v: list[DraftItem]) -> list[DraftItem]:
        return [i for i in v if i.name]


# Structured outputs take plain types only (no numeric ranges), so ranges are stated in the
# descriptions and enforced by the Draft validators above.
SCHEMA = {
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string",
                             "description": "What someone would type to find it, most common "
                                            "name first, e.g. 'Pin vise' or 'M3 screws, assorted'."},
                    "synonyms": {"type": "array", "items": {"type": "string"},
                                 "description": "Other names or spellings people search for."},
                    "qty": {"type": "integer", "description": "How many, at least 1."},
                    "confidence": {"type": "number",
                                   "description": "0 to 1: how sure the identification is."},
                    "notes": {"type": "string",
                              "description": "Any text read off the item or its bag, plus brand, "
                                             "size or model if visible. Empty if none."},
                    "photo": {"type": "integer",
                              "description": "The number of the photo that shows this item best."},
                    "box": {"type": "array", "items": {"type": "number"},
                            "description": "Where the item is in that photo, as four numbers "
                                           "[left, top, right, bottom], each a fraction from 0 "
                                           "to 1 of the photo's width (left, right) or height "
                                           "(top, bottom). Tight around the whole item."},
                    "region": {"type": "integer",
                               "description": "On a photo with numbered red outlines: the "
                                              "number on the outline around this item. 0 if "
                                              "it has no outline or the photo has none."},
                },
                "required": ["name", "synonyms", "qty", "confidence", "notes", "photo", "box",
                             "region"],
                "additionalProperties": False,
            },
        },
        "box_label_seen": {
            "type": "string",
            "description": "The inventory label visible on the container, like 'B017', exactly "
                           "as printed. Empty if no such label is in any photo.",
        },
    },
    "required": ["items", "box_label_seen"],
    "additionalProperties": False,
}

PROMPT = """\
These photos show the contents of one storage place in a home workshop, usually a box \
but sometimes a drawer, a shelf or a bench top: {location}. \
The contents were usually laid out and shot in several rounds, so most photos show a \
different batch of items; some may be a second angle or close-up of things already shown. \
I'm building a searchable \
inventory so I can find a tool later by typing its name, so the list needs to be complete \
and the names need to be the ones a person would search for.

List every distinct thing in the container:
- One entry per distinct tool or part. Identical tools are one entry with a quantity.
- A bag, bin or organizer of small parts is one entry for the whole bag ("M3 screws, \
assorted"), not one per part.
- An item that shows up in more than one photo is still one entry.
- Leave out the container itself, the table and anything clearly outside the container.

When you can't tell exactly what something is, still list it with your best description of \
what it looks like and give it a low confidence, so I know to check it by hand. Handwriting \
and printed text on bags or tools is often the best clue to what something is; copy it into \
the notes.

Each item gets its own picture in the inventory, cut out of these photos. So for every \
entry, say which photo shows it best (the photos are numbered above) and give a box around \
it in that photo: tight enough that the cut-out shows this item and not its neighbours, but \
without clipping any part of it. For an entry with a quantity, box the whole group if the \
pieces sit together, otherwise the clearest single one.
{outlines}
Containers carry an inventory label: a letter B, D or S followed by a number, such as B017, \
next to a QR code. Report it if you can read one."""


OUTLINES = """
{which} taken by a fixed overhead camera, and software has already outlined in red \
what it found on the mat, with a numbered tag on each outline. For an entry you can see in \
such a photo, give that photo's number and, as its region, the number on the outline around \
the item. I cut the picture from the outline, so the box only needs to be rough there. The \
outlines are a machine's guess, so go by what you see:
- An outline around a speck, a shadow or a scrap of tape gets no entry.
- If one outline holds several different things, list each as its own entry with that same \
region number and a careful box around just that thing.
- If one thing is split across several outlines, give the outline that holds most of it.
For every other photo, and for an item nothing is outlined around, the region is 0.
"""


def outlines_note(numbered: frozenset[int] | set[int]) -> str:
    """The prompt paragraph about station shots, or nothing when there are none."""
    if not numbered:
        return ""
    names = [f"Photo {n}" for n in sorted(numbered)]
    which = names[0] + " was" if len(names) == 1 else ", ".join(names[:-1]) + f" and {names[-1]} were"
    return OUTLINES.format(which=which)


# One item, re-read on the review page: from its cut-out, a close-up, a name the owner
# typed, or any mix of those.
ITEM_SCHEMA = {
    "type": "object",
    "properties": {k: SCHEMA["properties"]["items"]["items"]["properties"][k]
                   for k in ("name", "synonyms", "qty", "confidence", "notes")},
    "required": ["name", "synonyms", "qty", "confidence", "notes"],
    "additionalProperties": False,
}

ITEM_PROMPT = """\
This is one item from a storage container in a home workshop: {location}. I'm building a \
searchable inventory so I can find a tool later by typing its name, so I need the name a \
person would search for, the other names and spellings people use for it, and notes with \
anything that pins it down: text printed on it or its bag, brand, model, size.
{pictures}{named}
Notes are for facts someone might search for, or need to tell this item from a similar \
one. Don't repeat the name in them, don't describe the picture, and don't list what isn't \
visible or can't be told: leave that out."""

NAMED = """
I know what this is: {name}. Take that as correct even where a picture seems to say \
otherwise, since the first guess from the picture was wrong. Use my wording as the name, \
unchanged, and write the other names and the notes for that item. Details in my wording \
(tooth counts, sizes, part numbers) are facts worth repeating in the notes in a searchable \
form.
"""


# One thing photographed on its own (a bench power supply, a drill press): no container,
# no label. Usually an overall shot plus a close-up of its model plate.
OWN_ITEM_PROMPT = """\
{count} of one thing I own, a tool or piece of equipment kept here: {location}. It is \
too big or too fixed to live in a labelled box, so I photographed it by itself. I'm \
building a searchable inventory so I can find things later by typing a name, and so I have \
a record of exactly what I own.

Usually the first photo shows the whole thing and the others are close-ups of its label or \
model plate. Read those carefully: the brand, model number and ratings on a plate are the \
most useful part of the record.

Give me the name a person would search for, leading with what it is and then the brand and \
model when you can read them ("Bench power supply, Rigol DP832"); the other names and \
spellings people use for it; and notes with what pins it down: model and serial numbers, \
ratings, anything else printed on it. Notes are for facts someone might search for or need \
to tell this item from a similar one. Don't repeat the name in them, don't describe the \
photos, and don't list what isn't visible: leave that out. The quantity is 1 unless the \
photos plainly show several of the same thing."""


def pictures_note(cutout: bool, closeup: bool) -> str:
    """The prompt paragraph saying what each attached picture is."""
    if cutout and closeup:
        return ("\nPicture 1 is the item cut out of an overhead photo of the container's "
                "contents. Picture 2 is a close-up I took afterwards because the first "
                "picture didn't show enough: read its label and markings carefully.\n")
    if closeup:
        return "\nThe picture is a close-up of it: read its label and markings carefully.\n"
    if cutout:
        return "\nThe picture is the item cut out of an overhead photo of the container's contents.\n"
    return "\nThere is no picture of it.\n"


@dataclass
class VisionResult:
    draft: Draft
    raw: str
    usage: dict


class VisionError(RuntimeError):
    def __init__(self, message: str, raw: str = ""):
        super().__init__(message)
        self.raw = raw


class Vision(Protocol):
    def identify(self, images: list[bytes], location: str,
                 numbered: frozenset[int] = frozenset()) -> VisionResult: ...

    def describe(self, location: str, name: str = "", cutout: bytes | None = None,
                 closeup: bytes | None = None) -> DraftItem: ...

    def describe_own(self, photos: list[bytes], location: str) -> DraftItem: ...


def parse_draft(raw: str) -> Draft:
    """Validate the model's JSON. Raises VisionError with the raw text attached."""
    try:
        return Draft.model_validate(json.loads(raw))
    except (json.JSONDecodeError, ValidationError) as e:
        raise VisionError(f"model reply was not a valid draft: {e}", raw) from e


class ClaudeVision:
    def __init__(self, model: str, effort: str, client: anthropic.Anthropic | None = None):
        self.model = model
        self.effort = effort
        # Credentials come from the environment (ANTHROPIC_API_KEY).
        self.client = client or anthropic.Anthropic()

    def identify(self, images: list[bytes], location: str,
                 numbered: frozenset[int] = frozenset()) -> VisionResult:
        """`numbered`: the photos (1 = first) that carry the station's numbered outlines."""
        content: list[dict] = []
        for n, img in enumerate(images, start=1):
            content.append({"type": "text", "text": f"Photo {n}:"})
            content.append({"type": "image",
                            "source": {"type": "base64", "media_type": "image/jpeg",
                                       "data": base64.standard_b64encode(img).decode("ascii")}})
        content.append({"type": "text", "text": PROMPT.format(location=location,
                                                              outlines=outlines_note(numbered))})
        raw, usage = self._ask(content, SCHEMA, 16000)
        return VisionResult(draft=parse_draft(raw), raw=raw, usage=usage)

    def describe(self, location: str, name: str = "", cutout: bytes | None = None,
                 closeup: bytes | None = None) -> DraftItem:
        """Re-read one item. `name` is what the owner says it is (taken as fact)."""
        content: list[dict] = [
            {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                         "data": base64.standard_b64encode(img).decode("ascii")}}
            for img in (cutout, closeup) if img]
        content.append({"type": "text", "text": ITEM_PROMPT.format(
            location=location, pictures=pictures_note(bool(cutout), bool(closeup)),
            named=NAMED.format(name=name) if name else "")})
        raw, _ = self._ask(content, ITEM_SCHEMA, 4000)
        try:
            item = DraftItem.model_validate(json.loads(raw))
        except (json.JSONDecodeError, ValidationError) as e:
            raise VisionError(f"model reply was not a valid item: {e}", raw) from e
        if name:
            item.name = name           # the owner's wording stands
        return item

    def describe_own(self, photos: list[bytes], location: str) -> DraftItem:
        """Read one item photographed on its own: an overall shot plus close-ups."""
        content: list[dict] = [
            {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                         "data": base64.standard_b64encode(img).decode("ascii")}}
            for img in photos]
        count = "This is a photo" if len(photos) == 1 else f"These are {len(photos)} photos"
        content.append({"type": "text",
                        "text": OWN_ITEM_PROMPT.format(count=count, location=location)})
        raw, _ = self._ask(content, ITEM_SCHEMA, 4000)
        try:
            return DraftItem.model_validate(json.loads(raw))
        except (json.JSONDecodeError, ValidationError) as e:
            raise VisionError(f"model reply was not a valid item: {e}", raw) from e

    def _ask(self, content: list[dict], schema: dict, max_tokens: int) -> tuple[str, dict]:
        """One structured-output call; returns the reply text and the token usage."""
        try:
            response = self.client.beta.messages.create(
                model=self.model,
                max_tokens=max_tokens,
                output_config={"effort": self.effort,
                               "format": {"type": "json_schema", "schema": schema}},
                # If a safety classifier declines the request, the API re-runs it on a
                # fallback model inside the same call instead of failing the job.
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
                messages=[{"role": "user", "content": content}],
            )
        except anthropic.RateLimitError as e:
            raise VisionError(f"vision API rate limited: {e}") from e
        except anthropic.APIStatusError as e:
            raise VisionError(f"vision API error {e.status_code}: {e.message}") from e
        except anthropic.APIConnectionError as e:
            raise VisionError(f"vision API unreachable: {e}") from e

        raw = "".join(b.text for b in response.content if b.type == "text")
        if response.stop_reason == "refusal":
            raise VisionError("the model declined these photos", raw)
        if response.stop_reason == "max_tokens":
            raise VisionError("the item list was cut off; shoot the box in two batches", raw)
        usage = {"model": response.model,
                 "input_tokens": response.usage.input_tokens,
                 "output_tokens": response.usage.output_tokens}
        return raw, usage
