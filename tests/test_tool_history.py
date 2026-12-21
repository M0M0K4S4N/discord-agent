import asyncio
import json
from typing import cast

from bot.agent import Agent
from bot.config import AgentCfg, CompressionCfg
from bot.llm import LLMClient, LLMResult, ToolCall
from bot.tools import Tool
from tests.test_agent import FakeLLM, make_setup
from tests.test_compaction import _make


def _assistant(*ids):
    return {"role": "assistant", "content": "", "tool_calls": [
        {"id": i, "type": "function", "function": {"name": "read_skill", "arguments": "{}"}}
        for i in ids
    ]}


def _tool(id):
    return {"role": "tool", "tool_call_id": id, "content": f"result {id}"}


def _user(text):
    return {"role": "user", "content": text}


def _assert_tool_protocol(messages):
    pending = set()
    for m in messages:
        if m["role"] == "tool":
            assert m["tool_call_id"] in pending, "orphan tool result"
            pending.remove(m["tool_call_id"])
        else:
            assert not pending, "tool results interrupted by another role"
            if m["role"] == "assistant":
                pending = {c["id"] for c in m.get("tool_calls", [])}
    assert not pending, "missing tool results"


class StrictLLM(FakeLLM):
    async def chat(self, messages, tools):
        _assert_tool_protocol(messages)
        return await super().chat(messages, tools)


def test_parallel_tool_batch_keeps_screenshots_after_all_results(tmp_path):
    registry, skills, cfg = make_setup(tmp_path)
    path = tmp_path / "shot.png"
    path.write_bytes(b"\x89PNG")

    async def shot(ctx):
        return f"[image saved: {path} (4 bytes)]"

    registry.tools.append(Tool("shot", "screenshot", {}, shot))
    llm = StrictLLM([
        LLMResult(tool_calls=[ToolCall("a", "shot", {}),
                              ToolCall("b", "read_skill", {"name": "notes"})]),
        LLMResult(content="done"),
    ])
    agent = Agent(cfg.agent, cast(LLMClient, llm), skills, registry)
    assert asyncio.run(agent.run("s", "take shot and read notes")) == "done"
    payload = llm.seen[-1][0]
    assert [m["role"] for m in payload] == ["system", "user", "assistant", "tool", "tool", "user"]
    assert payload[-1]["content"][1]["type"] == "image_url"


def test_trim_does_not_cut_through_tool_group(tmp_path):
    registry, skills, _ = make_setup(tmp_path)
    llm = StrictLLM([LLMResult(content="done")])
    agent = Agent(AgentCfg(max_history=5), cast(LLMClient, llm), skills, registry)
    agent.sessions["s"] = [_user("first"), _assistant("a", "b"), _tool("a"), _tool("b"),
                           {"role": "assistant", "content": "previous answer"}]
    assert asyncio.run(agent.run("s", "again")) == "done"
    assert len(agent.sessions["s"]) <= 5
    assert llm.seen[0][0][-2]["content"] == "previous answer"


def test_compaction_does_not_keep_opening_assistant_without_its_results(tmp_path):
    agent, llm = _make(tmp_path, [LLMResult(content="done")],
                       CompressionCfg(context_length=100, threshold=0.5, protect_last_n=4))
    agent.sessions["s"] = [_user("first"), _assistant("a", "b"), _tool("a"), _tool("b")]
    for i in range(6):
        agent.sessions["s"] += [_user(f"question {i}"), {"role": "assistant", "content": "answer"}]
    agent._last_usage["s"] = 999
    assert asyncio.run(agent.run("s", "again")) == "done"
    assert len(llm.summary_prompts) == 1
    _assert_tool_protocol(agent.sessions["s"])


def test_restored_history_repairs_orphans_and_recovers_legacy_image_batch(tmp_path):
    registry, skills, cfg = make_setup(tmp_path)
    path = tmp_path / "shot.png"
    path.write_bytes(b"\x89PNG")
    note = {**_user("[images returned by shot — attached so you can see them]"), "image_paths": [str(path)]}
    legacy = [_tool("orphan"), _user("keep me"), _assistant("a", "b"), _tool("a"), note, _tool("b"),
              {**_assistant("c", "d"), "content": "interrupted assistant text"}, _tool("c")]
    state = cfg.state_dir / "s.json"
    state.parent.mkdir()
    state.write_text(json.dumps(legacy), encoding="utf-8")
    llm = StrictLLM([LLMResult(content="done")])
    agent = Agent(cfg.agent, cast(LLMClient, llm), skills, registry, state_dir=cfg.state_dir)
    assert asyncio.run(agent.run("s", "again")) == "done"
    payload = llm.seen[0][0]
    assert [m["tool_call_id"] for m in payload if m["role"] == "tool"] == ["a", "b"]
    assert any(m["content"] == "keep me" for m in payload)
    assert any(m["content"] == "interrupted assistant text" for m in payload)
    assert any(isinstance(m["content"], list) for m in payload)
    saved = json.loads(state.read_text(encoding="utf-8"))
    _assert_tool_protocol(saved)
    assert note in saved
    assert path.is_file()
