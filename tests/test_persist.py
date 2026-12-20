import asyncio
import json

from bot.agent import Agent
from bot.llm import LLMResult
from tests.test_agent import FakeLLM, make_setup


def test_session_roundtrip_and_restore(tmp_path):
    registry, skills, cfg = make_setup(tmp_path)
    state = tmp_path / "state"
    llm = FakeLLM([LLMResult(content=f"reply-{i}") for i in range(5)])
    agent = Agent(cfg.agent, llm, skills, registry, state_dir=state)

    asyncio.run(agent.run("chan-1", "hello"))
    f = state / "chan-1.json"
    assert f.exists()
    on_disk = json.loads(f.read_text(encoding="utf-8"))
    assert [m["role"] for m in on_disk] == ["system", "user", "assistant"]

    # a new Agent process restores history from disk
    llm2 = FakeLLM([LLMResult(content="second reply")])
    agent2 = Agent(cfg.agent, llm2, skills, registry, state_dir=state)
    asyncio.run(agent2.run("chan-1", "again"))
    sent = llm2.seen[0][0]
    assert len(sent) == 4  # system + restored user/assistant + new user
    assert sent[1]["content"] == "hello"
    assert sent[2]["content"] == "reply-0"


def test_reset_deletes_file(tmp_path):
    registry, skills, cfg = make_setup(tmp_path)
    state = tmp_path / "state"
    agent = Agent(cfg.agent, FakeLLM([LLMResult(content="r")]), skills, registry, state_dir=state)
    asyncio.run(agent.run("chan-2", "hi"))
    assert (state / "chan-2.json").exists()
    asyncio.run(agent.reset("chan-2"))
    assert not (state / "chan-2.json").exists()
    # next run starts fresh
    llm2 = FakeLLM([LLMResult(content="r2")])
    agent2 = Agent(cfg.agent, llm2, skills, registry, state_dir=state)
    asyncio.run(agent2.run("chan-2", "new talk"))
    assert len(llm2.seen[0][0]) == 2  # system + user only


def test_disabled_means_no_files(tmp_path):
    registry, skills, cfg = make_setup(tmp_path)
    agent = Agent(cfg.agent, FakeLLM([LLMResult(content="r")]), skills, registry, state_dir=None)
    asyncio.run(agent.run("chan-3", "hi"))
    assert not (tmp_path / "state").exists()
