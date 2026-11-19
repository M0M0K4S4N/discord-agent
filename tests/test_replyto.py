import asyncio
from types import SimpleNamespace

import discord
from bot.gateway import _referenced_context


class _Target:
    def __init__(self, fetched=None, fail=False):
        self._fetched = fetched
        self._fail = fail

    async def fetch_message(self, _id):
        if self._fail:
            resp = SimpleNamespace(status=404, reason="gone", headers={})
            raise discord.HTTPException(resp, "gone")
        return self._fetched


def _msg(content, author_name="alice"):
    return SimpleNamespace(
        content=content, author=SimpleNamespace(display_name=author_name))


def test_cached_reference_becomes_prefix():
    message = SimpleNamespace(reference=SimpleNamespace(cached_message=_msg("what is this?"), message_id=1))
    out = asyncio.run(_referenced_context(message, _Target()))
    assert out == "[replying to alice: what is this?]\n"


def test_fetched_reference_when_not_cached():
    message = SimpleNamespace(reference=SimpleNamespace(cached_message=None, message_id=42))
    out = asyncio.run(_referenced_context(message, _Target(_msg("from history", "bob"))))
    assert out == "[replying to bob: from history]\n"


def test_fetch_failure_returns_empty():
    message = SimpleNamespace(reference=SimpleNamespace(cached_message=None, message_id=42))
    out = asyncio.run(_referenced_context(message, _Target(fail=True)))
    assert out == ""


def test_no_reference():
    message = SimpleNamespace(reference=None)
    assert asyncio.run(_referenced_context(message, _Target())) == ""


def test_long_multiline_is_flattened_and_capped():
    body = "\n".join(f"line{i}" for i in range(50))
    message = SimpleNamespace(reference=SimpleNamespace(cached_message=_msg(body), message_id=1))
    out = asyncio.run(_referenced_context(message, _Target()))
    assert "\nline" not in out
    assert len(out) < 260  # 200-char cap + prefix
