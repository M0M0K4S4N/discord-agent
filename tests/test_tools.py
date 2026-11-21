import asyncio

from bot.config import AgentCfg, Config, DiscordCfg, IdentityCfg, LLMCfg, MemoryCfg, SessionsCfg, StatsCfg, ToolsCfg, WebUICfg
from bot.mcp_bridge import MCPManager
from bot.skills import SkillRegistry
from bot.tools import ToolContext, ToolRegistry, html_to_text


def make_registry(tmp_path, tools_cfg: ToolsCfg | None = None):
    ws = tmp_path / "ws"
    ws.mkdir()
    cfg = Config(
        bot_token="x", discord=DiscordCfg(), llm=LLMCfg(), agent=AgentCfg(),
        tools=tools_cfg or ToolsCfg(), identity=IdentityCfg(ws / "SYSTEM.md", ws / "SOUL.md"),
        memory=MemoryCfg(),
        sessions=SessionsCfg(), state_dir=ws / "state",
        stats=StatsCfg(), stats_db=ws / "state/stats.db",
        webui=WebUICfg(),
        skills_dirs=[], mcp_servers={}, workspace=ws,
    )
    registry = ToolRegistry(
        ToolContext(cfg=cfg, workspace=ws, skills=SkillRegistry([]), mcp=MCPManager({}, 30)))
    registry.rebuild()
    return registry, ws


def test_html_to_text_strips_script_and_style():
    text = html_to_text(
        "<html><head><script>evil()</script><style>x{}</style></head>"
        "<body><p>hello <b>world</b></p></body></html>")
    assert "hello" in text and "world" in text
    assert "evil" not in text


def test_file_tools_jail_and_roundtrip(tmp_path):
    registry, _ = make_registry(tmp_path)
    ok = asyncio.run(registry.dispatch("write_file", {"path": "notes/a.md", "content": "hi"}, False))
    assert ok.startswith("wrote")
    out = asyncio.run(registry.dispatch("read_file", {"path": "notes/a.md"}, False))
    assert "hi" in out
    listed = asyncio.run(registry.dispatch("list_files", {"path": "notes"}, False))
    assert "a.md" in listed
    bad = asyncio.run(registry.dispatch("write_file", {"path": "../escape.txt", "content": "x"}, False))
    assert bad.startswith("ERROR")
    assert not (tmp_path / "escape.txt").exists()


def test_dispatch_unknown_and_admin_gate(tmp_path):
    registry, _ = make_registry(
        tmp_path, ToolsCfg(web_fetch=False, web_search=False, files=False, shell=True))
    assert asyncio.run(registry.dispatch("nope", {}, False)).startswith("ERROR")
    out = asyncio.run(registry.dispatch("run_shell", {"command": "echo hi"}, False))
    assert "admin-only" in out
    out = asyncio.run(registry.dispatch("run_shell", {"command": "echo hi"}, True))
    assert "hi" in out and "exit=0" in out
