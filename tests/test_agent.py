import asyncio
import json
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


def test_tool_iteration_cap_wraps_up(tmp_path):
    """Cap hit -> one final no-tools call answers from what was gathered."""
    registry, skills, _ = make_setup(tmp_path)
    acfg = AgentCfg(max_tool_iterations=2)
    llm = FakeLLM([LLMResult(content="", tool_calls=[ToolCall(id=f"t{i}", name="read_skill",
                                                              arguments={"name": "notes"})])
                   for i in range(2)] + [LLMResult(content="WRAPPED-UP")])
    agent = Agent(acfg, llm, skills, registry)
    reply = asyncio.run(agent.run("s", "loop forever"))
    assert reply == "WRAPPED-UP"
    assert llm.seen[-1][1] is None  # wrap-up call had tools disabled
    assert agent.sessions["s"][-1]["content"] == "WRAPPED-UP"


def test_gateway_reload_updates_agent_cfg(tmp_path, monkeypatch):
    """_reload() swaps the new config into the agent — agent limits apply live."""
    from bot.gateway import AgentBot

    monkeypatch.setenv("DISCORD_BOT_TOKEN", "x")
    registry, skills, cfg = make_setup(tmp_path)
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        "discord:\n"
        "  token_env: DISCORD_BOT_TOKEN\n"
        "  admin_users: ['999']\n"
        f"skills: ['{tmp_path / 'skills'}']\n"
        "agent:\n"
        "  max_tool_iterations: 3\n",
        encoding="utf-8")
    llm = FakeLLM([LLMResult(content="ok")])
    agent = Agent(cfg.agent, llm, skills, registry)
    bot = AgentBot(cfg, str(cfg_path), agent, skills, registry, registry.ctx.mcp)
    assert agent.cfg.max_tool_iterations == 8
    assert bot._admin_ids == set()

    asyncio.run(bot._reload())

    assert agent.cfg.max_tool_iterations == 3
    assert bot.cfg.agent is agent.cfg
    assert bot._admin_ids == {999}


def test_tool_images_injected_for_vision(tmp_path):
    """MCP screenshots come back as [image saved: …] markers -> the next LLM call sees them."""
    from bot.tools import Tool

    registry, skills, cfg = make_setup(tmp_path)
    shots = cfg.workspace / "mcp_images"
    shots.mkdir(parents=True)
    png = shots / "shot.png"
    png.write_bytes(b"\x89PNG\r\n\x1a\nfake")

    async def shot(ctx, **kw):
        return f"ok [image saved: {png} (13 bytes)]"
    registry.tools.append(Tool("fake_shot", "pretend screenshot", {}, shot))

    llm = FakeLLM([
        LLMResult(content="", tool_calls=[ToolCall(id="t1", name="fake_shot", arguments={})]),
        LLMResult(content="I see it"),
    ])
    agent = Agent(cfg.agent, llm, skills, registry)
    reply = asyncio.run(agent.run("s1", "screenshot please"))
    assert reply == "I see it"
    msgs = agent.sessions["s1"]
    assert [m["role"] for m in msgs] == ["system", "user", "assistant", "tool", "user", "assistant"]
    # the session stores the note + file paths only — no base64 in history
    assert msgs[4]["content"] == "[images returned by fake_shot — attached so you can see them]"
    assert msgs[4]["image_paths"] == [str(png)]
    raw = json.dumps(msgs)
    assert "base64" not in raw
    # the follow-up LLM call actually carried the image parts (hydrated at prompt time)
    assert any(isinstance(m.get("content"), list)
               and any(p["type"] == "image_url" for p in m["content"])
               for m in llm.seen[1][0])


def test_image_paths_cap(tmp_path):
    """At most 3 images per tool call; missing files are skipped, not errors."""
    from bot.agent import _image_paths

    paths = []
    for i in range(5):
        p = tmp_path / f"a{i}.png"
        p.write_bytes(b"x")
        paths.append(p)
    marks = " ".join(f"[image saved: {p} (1 bytes)]" for p in paths)
    got = _image_paths(marks + " [image saved: /nonexistent/x.png (1 bytes)]")
    assert len(got) == 3
    assert all(Path(g).is_file() for g in got)
