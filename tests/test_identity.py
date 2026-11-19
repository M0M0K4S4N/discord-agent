import asyncio

from bot.agent import Agent
from bot.identity import IdentityStore
from bot.llm import LLMResult
from tests.test_agent import FakeLLM, make_setup


def test_missing_files_fall_back_to_defaults(tmp_path):
    ident = IdentityStore(tmp_path / "SYSTEM.md", tmp_path / "SOUL.md")
    assert ident.current.system_md == ""
    assert ident.current.soul_md == ""
    assert ident.label == "defaults"


def test_system_replaces_default_and_soul_is_appended(tmp_path):
    registry, skills, cfg = make_setup(tmp_path)
    (tmp_path / "SYSTEM.md").write_text("CUSTOM-SYSTEM-PROMPT", encoding="utf-8")
    (tmp_path / "SOUL.md").write_text("SOUL-TEXT-HERE", encoding="utf-8")
    ident = IdentityStore(tmp_path / "SYSTEM.md", tmp_path / "SOUL.md")
    assert ident.label == "SYSTEM+SOUL"

    agent = Agent(cfg.agent, FakeLLM([]), skills, registry, identity=ident)
    prompt = agent._system_prompt()
    assert "CUSTOM-SYSTEM-PROMPT" in prompt
    assert "helpful AI assistant" not in prompt  # default replaced by SYSTEM.md
    assert "# Who you are (soul)\nSOUL-TEXT-HERE" in prompt


def test_soul_only_keeps_config_system_prompt(tmp_path):
    registry, skills, cfg = make_setup(tmp_path)
    (tmp_path / "SOUL.md").write_text("ONLY-SOUL", encoding="utf-8")
    ident = IdentityStore(tmp_path / "SYSTEM.md", tmp_path / "SOUL.md")
    agent = Agent(cfg.agent, FakeLLM([]), skills, registry, identity=ident)
    prompt = agent._system_prompt()
    assert "helpful AI assistant" in prompt  # config default still in charge
    assert "ONLY-SOUL" in prompt


def test_reload_applies_to_live_sessions_without_reset(tmp_path):
    registry, skills, cfg = make_setup(tmp_path)
    ident = IdentityStore(tmp_path / "SYSTEM.md", tmp_path / "SOUL.md")
    llm = FakeLLM([LLMResult(content="a"), LLMResult(content="b")])
    agent = Agent(cfg.agent, llm, skills, registry, identity=ident)

    asyncio.run(agent.run("s1", "hi"))
    assert "SOUL" not in llm.seen[0][0][0]["content"]

    (tmp_path / "SOUL.md").write_text("SOUL-V2", encoding="utf-8")
    ident.reload()
    asyncio.run(agent.run("s1", "again"))

    system_on_second_call = llm.seen[1][0][0]["content"]
    assert "SOUL-V2" in system_on_second_call
