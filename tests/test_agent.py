import asyncio
from pathlib import Path

from bot.agent import Agent
from bot.config import AgentCfg, Config, DiscordCfg, IdentityCfg, LLMCfg, MemoryCfg, SessionsCfg, StatsCfg, ToolsCfg, WebUICfg
from bot.llm import LLMResult, ToolCall
from bot.mcp_bridge import MCPManager
from bot.skills import SkillRegistry
from bot.tools import ToolContext, ToolRegistry


class FakeLLM:
    def __init__(self, script):
        self.script = list(script)
        self.seen = []

    async def chat(self, messages, tools):
        self.seen.append((list(messages), tools))
        return self.script.pop(0)


def make_setup(tmp_path, agent_cfg: AgentCfg | None = None):
    skills_dir = tmp_path / "skills"
    (skills_dir / "notes").mkdir(parents=True)
    (skills_dir / "notes" / "SKILL.md").write_text(
        "---\nname: notes\ndescription: note taking\n---\nBODY-OF-NOTES", encoding="utf-8")
    skills = SkillRegistry([skills_dir])
    skills.reload()
    cfg = Config(
        bot_token="x", discord=DiscordCfg(), llm=LLMCfg(),
        agent=agent_cfg or AgentCfg(), tools=ToolsCfg(),
        identity=IdentityCfg(tmp_path / "SYSTEM.md", tmp_path / "SOUL.md"),
        memory=MemoryCfg(),
        sessions=SessionsCfg(), state_dir=tmp_path / "state",
        stats=StatsCfg(), stats_db=tmp_path / "state/stats.db",
        webui=WebUICfg(),
        skills_dirs=[skills_dir], mcp_servers={}, workspace=tmp_path / "ws",
    )
    registry = ToolRegistry(
        ToolContext(cfg=cfg, workspace=cfg.workspace, skills=skills, mcp=MCPManager({}, 30)))
    registry.rebuild()
    return registry, skills, cfg


def test_agent_uses_read_skill_then_answers(tmp_path):
    registry, skills, cfg = make_setup(tmp_path)
    llm = FakeLLM([
        LLMResult(content="", tool_calls=[ToolCall(id="t1", name="read_skill",
                                                   arguments={"name": "notes"})]),
        LLMResult(content="done: loaded notes"),
    ])
    agent = Agent(cfg.agent, llm, skills, registry)

    reply = asyncio.run(agent.run("s1", "save this", is_admin=False))

    assert reply == "done: loaded notes"
    msgs = agent.sessions["s1"]
    assert [m["role"] for m in msgs] == ["system", "user", "assistant", "tool", "assistant"]
    assert "BODY-OF-NOTES" in msgs[3]["content"]
    assert msgs[3]["tool_call_id"] == "t1"
    tool_names = [t["function"]["name"] for t in llm.seen[0][1]]
    assert "read_skill" in tool_names


def test_history_trim(tmp_path):
    registry, skills, _ = make_setup(tmp_path)
    acfg = AgentCfg(max_history=5)
    llm = FakeLLM([LLMResult(content=f"r{i}") for i in range(10)])
    agent = Agent(acfg, llm, skills, registry)
    for i in range(6):
        asyncio.run(agent.run("s", f"m{i}"))
    msgs = agent.sessions["s"]
    assert len(msgs) <= 5
    assert msgs[0]["role"] == "system"
    assert msgs[-1]["content"] == "r5"


def test_tool_iteration_cap(tmp_path):
    registry, skills, _ = make_setup(tmp_path)
    acfg = AgentCfg(max_tool_iterations=2)
    llm = FakeLLM([LLMResult(content="", tool_calls=[ToolCall(id=f"t{i}", name="read_skill",
                                                              arguments={"name": "notes"})])
                   for i in range(10)])
    agent = Agent(acfg, llm, skills, registry)
    reply = asyncio.run(agent.run("s", "loop forever"))
    assert "too many tool iterations" in reply
