import asyncio
from types import SimpleNamespace as NS

from aiohttp.test_utils import TestClient, TestServer

from bot.knowledge import KnowledgeStore
from bot.skills import SkillRegistry
from bot.stats import ChannelStats
from bot import webui
from bot.webui import WebUI


def test_overview_reads_running_state(tmp_path, monkeypatch):
    monkeypatch.setattr(webui, "ADMIN_DIST", tmp_path / "missing-build")
    root = tmp_path / "skills"
    skill = root / "guide" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("---\nname: guide\ndescription: Test workflow\n---\nUse the guide.\n")
    registry = SkillRegistry([root])
    registry.reload()
    kb = KnowledgeStore(tmp_path / "knowledge.db")
    counters = ChannelStats(messages=12, llm_calls=8, prompt_tokens=2345)
    agent = NS(stats=NS(totals=lambda: counters, uptime=lambda: "1h 2m"))
    ui = WebUI(NS(
        cfg=NS(llm=NS(model="overview-model", base_url="http://localhost/v1"),
               mcp_servers={}, webui=NS(token="test-token", host="127.0.0.1", port=8321)),
        agent=agent, skills=registry, registry=NS(tools=[], ctx=NS(knowledge=kb)),
    ))

    async def flow():
        async with TestClient(TestServer(ui._make_app())) as client:
            page = await (await client.get("/")).text()
            assert '<section data-tab="overview" class="active">' in page
            assert 'href="#skills"' in page
            assert (await client.get("/api/status")).status == 401
            auth = {"X-Auth": "test-token"}
            response = await client.get("/api/status", headers=auth)
            assert response.status == 200
            assert response.headers["Cache-Control"] == "no-store"
            status = await response.json()
            assert status["model"] == "overview-model"
            assert status["uptime"] == "1h 2m"
            assert status["messages"] == 12 and status["llm calls"] == 8
            assert status["tokens in"] == "2,345" and status["tools"] == 0
            assert status["loaded skills"] == 1 and status["knowledge docs"] == 0
            skill.rename(skill.with_name(".SKILL.md.disabled"))
            registry.reload()
            agent.stats = None
            ui.gateway.registry.ctx.knowledge = None
            status = await (await client.get("/api/status", headers=auth)).json()
            assert status["loaded skills"] == 0
            assert not {"messages", "uptime", "knowledge docs"}.intersection(status)

    try:
        asyncio.run(flow())
    finally:
        kb.close()
