import asyncio

from bot.gateway import build_message_payload


class FakeAtt:
    def __init__(self, filename="x.png", content_type="image/png", size=10, data=b"\x89PNG-data"):
        self.filename = filename
        self.content_type = content_type
        self.size = size
        self.data = data

    async def read(self) -> bytes:
        return self.data


def test_image_becomes_base64_part():
    payload = asyncio.run(build_message_payload("what is this?", [FakeAtt()], 8, 3))
    assert isinstance(payload, list)
    assert payload[0] == {"type": "text", "text": "what is this?"}
    url = payload[1]["image_url"]["url"]
    assert url.startswith("data:image/png;base64,")


def test_oversized_image_falls_back_to_note():
    payload = asyncio.run(build_message_payload("look", [FakeAtt(size=9 * 1024 * 1024)], 8, 3))
    assert isinstance(payload, str)
    assert "[attachment: x.png]" in payload and "look" in payload


def test_image_cap_and_non_image_notes():
    atts = [FakeAtt(filename=f"a{i}.png") for i in range(4)] + [FakeAtt(filename="doc.pdf", content_type="application/pdf")]
    payload = asyncio.run(build_message_payload("hi", atts, 8, 3))
    assert isinstance(payload, list)
    assert sum(1 for p in payload if p["type"] == "image_url") == 3
    text = payload[0]["text"]
    assert "[attachment: a3.png]" in text
    assert "[attachment: doc.pdf]" in text
    assert "hi" in text


def test_images_only_message_gets_placeholder_text():
    payload = asyncio.run(build_message_payload("", [FakeAtt()], 8, 3))
    assert payload[0]["text"] == "(images attached)"


def test_no_attachments_returns_plain_string():
    assert asyncio.run(build_message_payload("hello", [], 8, 3)) == "hello"
