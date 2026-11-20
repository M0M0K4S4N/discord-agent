import asyncio
import json
from pathlib import Path

from bot.agent import Agent
from bot.llm import LLMResult, ToolCall
from bot.stats import Stats
from tests.test_agent import FakeLLM, make_setup


def _agent(tmp_path, stats):
    registry, skills, cfg = make_setup(tmp_path)
    llm = FakeLLM([
        LLMResult(content="", prompt_tokens=100, completion_tokens=10,
                  tool_calls=[ToolCall(id="t1", name="read_skill", arguments={"name": "notes"})]),
        LLMResult(content="done", prompt_tokens=150, completion_tokens=20),
        LLMResult(content="other channel", prompt_tokens=50, completion_tokens=5),
    ])
    return Agent(cfg.agent, llm, skills, registry, state_dir=tmp_path / "state", stats=stats)


def test_per_channel_counters(tmp_path):
    stats = Stats(tmp_path / "stats")
    agent = _agent(tmp_path, stats)

    asyncio.run(agent.run("chan-A", "hi"))
    asyncio.run(agent.run("chan-B", "hello"))

    a, b = stats.for_channel("chan-A"), stats.for_channel("chan-B")
    assert (a.messages, a.replies) == (1, 1)
    assert a.llm_calls == 2 and a.prompt_tokens == 250 and a.completion_tokens == 30
    assert a.tool_calls == {"read_skill": 1}
    assert (b.messages, b.llm_calls) == (1, 1)

    t = stats.totals()
    assert t.messages == 2 and t.llm_calls == 3 and t.prompt_tokens == 300
    assert (tmp_path / "stats").is_dir() and (tmp_path / "stats" / "chan-A.json").exists()

    text = stats.render("test-model", current="chan-A")
    assert "this channel: messages 1" in text and "read_skill ×1" in text
    assert "all channels (2): messages 2" in text
    assert "ram " in text and "(peak)" in text


def test_stats_survive_restart(tmp_path):
    stats = Stats(tmp_path / "stats")
    agent = _agent(tmp_path, stats)
    asyncio.run(agent.run("chan-A", "hi"))
    on_disk = json.loads((tmp_path / "stats" / "chan-A.json").read_text(encoding="utf-8"))
    assert on_disk["messages"] == 1 and on_disk["prompt_tokens"] == 250

    # fresh Stats instance (simulated restart) restores the same channel
    stats2 = Stats(tmp_path / "stats")
    cs = stats2.for_channel("chan-A")
    assert cs.messages == 1 and cs.llm_calls == 2 and cs.tool_calls == {"read_skill": 1}
    assert stats2.totals().messages == 1
    assert stats2.channel_count() == 1


def test_stats_disabled(tmp_path):
    registry, skills, cfg = make_setup(tmp_path)
    llm = FakeLLM([LLMResult(content="ok")])
    stats = Stats(None)  # no persistence; in-memory still counts
    agent = Agent(cfg.agent, llm, skills, registry, stats=stats)
    asyncio.run(agent.run("s1", "hi"))
    assert stats.for_channel("s1").replies == 1
    assert not (tmp_path / "stats").exists()
