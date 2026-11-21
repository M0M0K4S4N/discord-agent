import asyncio

from bot.agent import Agent
from bot.config import AgentCfg, Config, DiscordCfg, IdentityCfg, LLMCfg, MemoryCfg, SessionsCfg, StatsCfg, ToolsCfg, WebUICfg
from bot.llm import LLMResult
from bot.mcp_bridge import MCPManager
from bot.skills import SkillRegistry
from bot.tools import ToolContext, ToolRegistry
from tests.test_agent import FakeLLM


def _registry(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    cfg = Config(
        bot_token="x", discord=DiscordCfg(), llm=LLMCfg(), agent=AgentCfg(),
        tools=ToolsCfg(web_fetch=False, web_search=False),
        identity=IdentityCfg(ws / "SYSTEM.md", ws / "SOUL.md"), memory=MemoryCfg(),
        sessions=SessionsCfg(), state_dir=ws / "state",
        stats=StatsCfg(), stats_db=ws / "state/stats.db",
        webui=WebUICfg(),
        skills_dirs=[], mcp_servers={}, workspace=ws,
    )
    reg = ToolRegistry(ToolContext(cfg=cfg, workspace=ws, skills=SkillRegistry([]), mcp=MCPManager({}, 30)))
    reg.rebuild()
    return cfg, reg, ws


def test_memory_tools_roundtrip(tmp_path):
    cfg, reg, ws = _registry(tmp_path)
    names = [t.name for t in reg.tools]
    assert "memory_read" in names and "memory_write" in names

    out = asyncio.run(reg.dispatch("memory_read", {}, False))
    assert out == "(memory is empty — nothing saved yet)"

    out = asyncio.run(reg.dispatch("memory_write", {"content": "user likes cats"}, False))
    assert "memory saved" in out
    assert (ws / "MEMORY.md").read_text(encoding="utf-8") == "user likes cats"
    assert "user likes cats" in asyncio.run(reg.dispatch("memory_read", {}, False))


def test_memory_injected_into_prompt_and_truncated(tmp_path):
    cfg, reg, ws = _registry(tmp_path)
    skills = SkillRegistry([])
    skills.reload()
    agent = Agent(cfg.agent, FakeLLM([]), skills, reg)

    # empty memory -> hint present, no file content
    prompt = agent._system_prompt()
    assert "(empty — use memory_write" in prompt

    (ws / "MEMORY.md").write_text("FAVORITE-CAT-FACT", encoding="utf-8")
    prompt = agent._system_prompt()
    assert "FAVORITE-CAT-FACT" in prompt

    # truncation: cap below file size -> note appears, file head still shown
    cfg.memory.max_prompt_chars = 5
    prompt = agent._system_prompt()
    assert "FAVOR" in prompt and "(truncated — use memory_read" in prompt


def test_memory_disabled(tmp_path):
    cfg, reg, ws = _registry(tmp_path)
    cfg.memory.enabled = False
    reg.rebuild()
    assert not any(t.name.startswith("memory_") for t in reg.tools)

    skills = SkillRegistry([]); skills.reload()
    agent = Agent(cfg.agent, FakeLLM([]), skills, reg)
    assert "Long-term memory" not in agent._system_prompt()
