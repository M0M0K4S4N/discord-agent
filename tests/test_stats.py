import asyncio

from bot.agent import Agent
from bot.llm import LLMResult, ToolCall
from bot.stats import Stats
from tests.test_agent import FakeLLM, make_setup


def test_stats_counters(tmp_path):
    registry, skills, cfg = make_setup(tmp_path)
    stats = Stats()
    llm = FakeLLM([
        LLMResult(content="", prompt_tokens=100, completion_tokens=10,
                  tool_calls=[ToolCall(id="t1", name="read_skill", arguments={"name": "notes"})]),
        LLMResult(content="done", prompt_tokens=150, completion_tokens=20),
    ])
    agent = Agent(cfg.agent, llm, skills, registry, stats=stats)

    asyncio.run(agent.run("s1", "hi", is_admin=False))

    assert stats.messages == 1
    assert stats.replies == 1
    assert stats.llm_calls == 2
    assert stats.prompt_tokens == 250 and stats.completion_tokens == 30
    assert stats.tool_calls == {"read_skill": 1}

    text = stats.render("test-model")
    assert "messages 1" in text and "llm calls 2" in text
    assert "read_skill ×1" in text and "test-model" in text
    assert "ram " in text and "(peak)" in text


def test_stats_none_is_safe(tmp_path):
    registry, skills, cfg = make_setup(tmp_path)
    llm = FakeLLM([LLMResult(content="ok")])
    agent = Agent(cfg.agent, llm, skills, registry, stats=None)  # disabled
    assert asyncio.run(agent.run("s1", "hi")) == "ok"
