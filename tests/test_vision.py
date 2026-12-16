import io
import json

import pytest
from PIL import Image

from intake.storage import BadPhoto, downsize
from intake.vision import SCHEMA, Draft, VisionError, parse_draft

from .conftest import jpeg


def test_parse_draft_cleans_values():
    d = parse_draft('{"items": [{"name": " Pin vise ", "synonyms": ["pin vice", " "], '
                    '"qty": 0, "confidence": 1.7, "notes": ""}, '
                    '{"name": " ", "synonyms": [], "qty": 1, "confidence": 0.5, "notes": ""}], '
                    '"box_label_seen": "B017"}')
    assert len(d.items) == 1
    item = d.items[0]
    assert (item.name, item.synonyms, item.qty, item.confidence) == ("Pin vise", ["pin vice"], 1, 1.0)
    assert d.box_label_seen == "B017"


@pytest.mark.parametrize("raw", ["not json", '{"items": "nope"}', '{"box_label_seen": ""}'])
def test_parse_draft_rejects(raw):
    with pytest.raises(VisionError) as e:
        parse_draft(raw)
    assert e.value.raw == raw


def test_schema_matches_model():
    item = SCHEMA["properties"]["items"]["items"]
    assert set(item["required"]) == set(item["properties"]) == {
        "name", "synonyms", "qty", "confidence", "notes", "photo", "box", "region"}
    assert set(SCHEMA["required"]) == set(Draft.model_fields)


def test_downsize_limits_long_edge_and_applies_orientation():
    out = Image.open(io.BytesIO(downsize(jpeg(3000, 1500), 2000)))
    assert out.size == (2000, 1000) and out.format == "JPEG"
    # EXIF orientation 6 = rotate 90° to view upright.
    src = Image.new("RGB", (400, 200), "red")
    exif = src.getexif()
    exif[0x0112] = 6
    buf = io.BytesIO()
    src.save(buf, "JPEG", exif=exif)
    assert Image.open(io.BytesIO(downsize(buf.getvalue(), 2000))).size == (200, 400)
    assert Image.open(io.BytesIO(downsize(jpeg(300, 200), 2000))).size == (300, 200)


def test_downsize_rejects_non_images():
    with pytest.raises(BadPhoto):
        downsize(b"definitely not an image", 2000)


def claude(handler):
    import anthropic
    import httpx2 as httpx

    from intake.vision import ClaudeVision
    client = anthropic.Anthropic(api_key="test", max_retries=0,
                                 http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    return ClaudeVision("claude-opus-5-5", "medium", client)


def reply(text, stop_reason="end_turn"):
    return {"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
            "content": [{"type": "text", "text": text}], "stop_reason": stop_reason,
            "stop_sequence": None, "usage": {"input_tokens": 1200, "output_tokens": 80}}


def test_claude_request_shape_and_reply_parsing():
    import json

    import httpx2 as httpx
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        seen["beta"] = request.headers.get("anthropic-beta", "")
        return httpx.Response(200, json=reply(
            '{"items": [{"name": "Pin vise", "synonyms": [], "qty": 1, "confidence": 0.9, '
            '"notes": ""}], "box_label_seen": "B017"}'))

    result = claude(handler).identify([jpeg(), jpeg()], "B017 – Riveting")
    body = seen["body"]
    assert body["model"] == "claude-opus-5-5" and body["fallbacks"] == "default"
    assert "server-side-fallback-2026-07-01" in seen["beta"]
    assert body["output_config"]["effort"] == "medium"
    assert body["output_config"]["format"]["type"] == "json_schema"
    assert "thinking" not in body and "temperature" not in body
    content = body["messages"][0]["content"]
    assert [c["type"] for c in content] == ["text", "image", "text", "image", "text"]
    assert content[0]["text"] == "Photo 1:" and content[2]["text"] == "Photo 2:"
    assert content[1]["source"]["media_type"] == "image/jpeg"
    assert "B017 – Riveting" in content[4]["text"]
    assert result.draft.items[0].name == "Pin vise"
    assert result.usage == {"model": "claude-opus-5-5", "input_tokens": 1200, "output_tokens": 80}


def test_claude_failures_become_vision_errors():
    import httpx2 as httpx
    with pytest.raises(VisionError, match="declined"):
        claude(lambda r: httpx.Response(200, json=reply("", "refusal"))).identify([jpeg()], "B1")
    with pytest.raises(VisionError, match="cut off"):
        claude(lambda r: httpx.Response(200, json=reply('{"items": [', "max_tokens"))).identify([jpeg()], "B1")
    with pytest.raises(VisionError, match="401"):
        claude(lambda r: httpx.Response(401, json={"type": "error", "error": {
            "type": "authentication_error", "message": "invalid x-api-key"}})).identify([jpeg()], "B1")
    with pytest.raises(VisionError, match="rate limited"):
        claude(lambda r: httpx.Response(429, json={"type": "error", "error": {
            "type": "rate_limit_error", "message": "slow down"}})).identify([jpeg()], "B1")


def test_item_boxes_are_kept_only_when_usable():
    def box(value, photo=1):
        return parse_draft(json.dumps({"box_label_seen": "", "items": [
            {"name": "Pin vise", "synonyms": [], "qty": 1, "confidence": 0.9, "notes": "",
             "photo": photo, "box": value}]})).items[0]

    assert box([0.1, 0.2, 0.5, 0.6]).box == [0.1, 0.2, 0.5, 0.6]
    assert box([-0.2, 0.2, 1.4, 0.6]).box == [0.0, 0.2, 1.0, 0.6]      # clamped to the photo
    assert box([0.5, 0.2, 0.1, 0.6]).box == []                         # left and right swapped
    assert box([0.1, 0.2, 0.5]).box == []                              # not four numbers
    assert box([], photo=-3).photo == 0
    # A reply from before boxes existed still parses.
    old = parse_draft('{"items": [{"name": "Awl"}], "box_label_seen": ""}').items[0]
    assert old.photo == 0 and old.box == []
