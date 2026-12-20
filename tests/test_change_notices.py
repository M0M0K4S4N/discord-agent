import asyncio
from typing import cast
from unittest.mock import AsyncMock, call

import pytest
from aiohttp.test_utils import TestClient, TestServer

from bot.agent import Agent
from bot.config import load_config
from bot.gateway import AgentBot
from bot.llm import LLMClient, LLMResult, ToolCall
from tests.test_agent import FakeLLM
from tests.test_content_management import make_ui
from tests.test_memory import _registry
from tests.test_webui import SAMPLE


MEMORY = "🧠 **Memory updated**"
CONFIG = "⚙️ **Config saved** — reload or restart to apply changes."


def test_agent_memory_notice_and_redacted_progress(tmp_path, caplog):
    cfg, registry, ws = _registry(tmp_path)
    cfg.discord.change_notice_channel_id = "222"
    gateway = object.__new__(AgentBot)
    gateway.cfg = cfg
    send = AsyncMock(return_value=True)
    gateway.send_to_channel = send
    registry.ctx.memory_notice = gateway.notify_memory
    private = "private memory fixture @everyone"
    llm = FakeLLM([
        LLMResult(content="", tool_calls=[
            ToolCall(id="a", name="memory_write", arguments={"content": private}),
            ToolCall(id="b", name="memory_read", arguments={}),
            ToolCall(id="c", name="memory_write", arguments={"content": private}),
        ]),
        LLMResult(content="Done", tool_calls=[]),
    ])
    agent = Agent(cfg.agent, cast(LLMClient, llm), registry.ctx.skills, registry)
    progress = AsyncMock()
    agent.progress = progress
    with caplog.at_level("INFO"):
        assert asyncio.run(agent.run("111", "Save a note")) == "Done"
    assert (ws / "MEMORY.md").read_text() == private
    send.assert_awaited_once_with("111", MEMORY)
    assert private not in caplog.text
    assert private not in repr(progress.await_args_list)
    assert "memory unchanged" in repr(progress.await_args_list)


def test_admin_save_notices(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "fixture-token")
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(SAMPLE)
    ui = make_ui(tmp_path, None)
    gateway = object.__new__(AgentBot)
    gateway.cfg = load_config(cfg_path)
    gateway.cfg.discord.change_notice_channel_id = "222"
    send = AsyncMock(return_value=True)
    gateway.send_to_channel = send
    ui.gateway.cfg_path = cfg_path
    ui.gateway.notify_change = gateway.notify_change
    auth = {"X-Auth": "test-token"}

    async def flow():
        async with TestClient(TestServer(ui._make_app())) as c:
            editor = "/api/editor/memory"
            initial = await (await c.get(editor, headers=auth)).json()
            body = {"revision": initial["revision"], "content": "private note"}
            assert (await c.put(editor, json=body)).status == 401
            saved = await c.put(editor, headers=auth, json=body)
            assert saved.status == 200
            assert (await c.put(editor, headers=auth, json=body)).status == 409
            assert (await c.put(editor, headers=auth, json=await saved.json())).status == 200

            form = "/api/config/form"
            raw = "/api/config"
            updates = {"values": {"llm": {"model": "different"}}}
            assert (await c.post(form, headers=auth, json=updates)).status == 200
            assert (await c.post(form, headers=auth, json=updates)).status == 200
            assert (await c.post(raw, headers=auth, json={"raw": "x: ["})).status == 400
            assert (await c.post(raw, headers=auth, json={"raw": SAMPLE, "revision": "stale"})).status == 409
            assert (await c.post(raw, headers=auth, json={"raw": SAMPLE})).status == 200
            assert (await c.post(raw, headers=auth, json={"raw": SAMPLE})).status == 200
            assert send.await_args_list == [
                call("222", MEMORY), call("222", CONFIG), call("222", CONFIG),
            ]

            gateway.cfg.discord.change_notice_channel_id = ""
            assert (await c.post(form, headers=auth, json=updates)).status == 200
            assert send.await_count == 3

            gateway.cfg.discord.change_notice_channel_id = "222"
            send.side_effect = RuntimeError("private transport details")
            assert (await c.post(raw, headers=auth, json={"raw": SAMPLE})).status == 200
            assert cfg_path.read_text() == SAMPLE
            assert send.await_count == 4
            assert "Could not deliver config change notice" in caplog.text
            assert "private transport details" not in caplog.text

    asyncio.run(flow())


@pytest.mark.parametrize(("raw", "expected"), [
    ('""', ""), ('"123456789012345678"', "123456789012345678"),
    ("123456789012345678", "123456789012345678"), ("true", None), ("-1", None),
    ('"<#123>"', None),
])
def test_notice_channel_config(tmp_path, monkeypatch, raw, expected):
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "fixture-token")
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(f"discord:\n  change_notice_channel_id: {raw}\n")
    if expected is None:
        with pytest.raises(ValueError, match="numeric Discord ID"):
            load_config(cfg_path)
    else:
        assert load_config(cfg_path).discord.change_notice_channel_id == expected
