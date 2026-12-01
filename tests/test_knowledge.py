"""Tests for the knowledge store, its tools and the webui endpoints."""

import asyncio
from types import SimpleNamespace

import aiohttp
import pytest
from aiohttp import web

from bot.config import (AgentCfg, Config, DiscordCfg, IdentityCfg, KnowledgeCfg,
                        LLMCfg, MemoryCfg, SessionsCfg, StatsCfg, ToolsCfg,
                        WebUICfg, load_config)
from bot.knowledge import KnowledgeStore
from bot.mcp_bridge import MCPManager
from bot.skills import SkillRegistry
from bot.tools import ToolContext, ToolRegistry
from bot.webui import WebUI


@pytest.fixture
def kb(tmp_path):
    return KnowledgeStore(tmp_path / "kb.db", max_doc_chars=1000)


# ---------- store ----------

def test_add_and_search_thai_substring(kb):
    doc_id = kb.add("คู่มือ deploy", "รัน docker compose up -d แล้วรอ healthcheck", tags="deploy ops")
    hits = kb.search("compose")
    assert [h["id"] for h in hits] == [doc_id]
    assert "[" in hits[0]["snippet"] and "]" in hits[0]["snippet"]
    assert kb.search("คู่มือ")  # Thai title, no spaces


def test_search_finds_english_and_tags(kb):
    kb.add("Release checklist", "bump version, tag, push image", tags="release ci")
    assert kb.search("checklist")
    assert kb.search("release ci")


def test_short_query_falls_back_to_like(kb):
    doc_id = kb.add("ใจดี", "รหัสผ่านใหม่คือ abc")
    hits = kb.search("ใจ")  # 2 chars < trigram minimum
    assert [h["id"] for h in hits] == [doc_id]


def test_search_miss_and_empty_query(kb):
    kb.add("x", "y")
    assert kb.search("nothing-here") == []
    assert kb.search("") == []


def test_get_list_delete(kb):
    a = kb.add("first", "alpha")
    b = kb.add("second", "beta")
    assert kb.get(a)["content"] == "alpha"
    assert kb.get("999") is None and kb.get("abc") is None
    listed = kb.list()
    assert {r["id"] for r in listed} == {a, b}
    assert kb.delete(a) is True
    assert kb.delete(a) is False
    assert kb.count() == 1


def test_upsert_by_source_reindexes(kb):
    first = kb.add("notes", "roadmap Q1", source="/tmp/notes.md")
    again = kb.add("notes", "roadmap Q2", source="/tmp/notes.md")
    assert first == again
    assert kb.count() == 1
    assert kb.get(first)["content"] == "roadmap Q2"
    assert kb.search("Q2"), "FTS index must reflect the update"
    assert kb.search("Q1") == []


def test_content_is_capped(kb):
    doc_id = kb.add("big", "x" * 5000)
    assert len(kb.get(doc_id)["content"]) == 1000


def test_import_dirs_adds_and_updates(tmp_path):
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    (inbox / "meeting.md").write_text("# บันทึกประชุม\nคุยเรื่อง roadmap Q1", encoding="utf-8")
    (inbox / "faq.txt").write_text("คำถามที่พบบ่อย: รีเซ็ตรหัสยังไง", encoding="utf-8")
    (inbox / "skip.pdf").write_text("not imported", encoding="utf-8")
    store = KnowledgeStore(tmp_path / "kb.db", import_dirs=[inbox])

    assert store.import_dirs_now() == (2, 0, 0)
    assert store.count() == 2
    assert store.search("roadmap")
    titles = {r["title"] for r in store.list()}
    assert "บันทึกประชุม" in titles  # first markdown heading wins

    assert store.import_dirs_now() == (0, 0, 2)  # unchanged files are skipped

    (inbox / "meeting.md").write_text("# บันทึกประชุม\nคุยเรื่อง roadmap Q2", encoding="utf-8")
    assert store.import_dirs_now() == (0, 1, 1)
    assert store.count() == 2
    assert store.search("Q2")


def test_import_missing_dir_is_noop(tmp_path):
    store = KnowledgeStore(tmp_path / "kb.db", import_dirs=[tmp_path / "nope"])
    assert store.import_dirs_now() == (0, 0, 0)
    assert store.count() == 0


# ---------- config ----------

def test_config_loads_knowledge_section(tmp_path, monkeypatch):
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "x")
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        "discord:\n  token_env: DISCORD_BOT_TOKEN\n"
        "knowledge:\n  enabled: true\n  db: state/my-kb.db\n  search_limit: 3\n",
        encoding="utf-8")
    cfg = load_config(str(cfg_path))
    assert cfg.knowledge.enabled is True
    assert cfg.knowledge.search_limit == 3
    assert cfg.knowledge_db == tmp_path / "state/my-kb.db"


def test_config_knowledge_defaults(tmp_path, monkeypatch):
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "x")
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text("discord:\n  token_env: DISCORD_BOT_TOKEN\n", encoding="utf-8")
    cfg = load_config(str(cfg_path))
    assert cfg.knowledge == KnowledgeCfg()
    assert cfg.knowledge_db == tmp_path / "state/knowledge.db"


# ---------- tools ----------

def make_registry(tmp_path, store):
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    cfg = Config(
        bot_token="x", discord=DiscordCfg(), llm=LLMCfg(), agent=AgentCfg(),
        tools=ToolsCfg(), identity=IdentityCfg(ws / "SYSTEM.md", ws / "SOUL.md"),
        memory=MemoryCfg(), sessions=SessionsCfg(), state_dir=ws / "state",
        stats=StatsCfg(), stats_db=ws / "state/stats.db", webui=WebUICfg(),
        skills_dirs=[], mcp_servers={}, workspace=ws,
    )
    registry = ToolRegistry(ToolContext(cfg=cfg, workspace=ws, skills=SkillRegistry([]),
                                        mcp=MCPManager({}, 30), knowledge=store))
    registry.rebuild()
    return registry


def test_kb_tools_roundtrip(tmp_path):
    store = KnowledgeStore(tmp_path / "kb.db")
    reg = make_registry(tmp_path, store)

    async def calls():
        add = await reg.dispatch("kb_add", {"title": "รหัส wifi", "content": "ssid: nexus / pass: 1234"},
                                 is_admin=False)
        assert "stored as doc" in add
        found = await reg.dispatch("kb_search", {"query": "nexus"}, is_admin=False)
        assert "[1]" in found and "ssid" in found
        full = await reg.dispatch("kb_get", {"id": "1"}, is_admin=False)
        assert "pass: 1234" in full
        listed = await reg.dispatch("kb_list", {}, is_admin=False)
        assert "รหัส wifi" in listed
        missing = await reg.dispatch("kb_get", {"id": "77"}, is_admin=False)
        assert "no doc with id 77" in missing
        denied = await reg.dispatch("kb_delete", {"id": "1"}, is_admin=False)
        assert "admin" in denied.lower()
        ok = await reg.dispatch("kb_delete", {"id": "1"}, is_admin=True)
        assert "deleted doc 1" in ok
        assert store.count() == 0

    asyncio.run(calls())


def test_kb_tools_absent_when_disabled(tmp_path):
    reg = make_registry(tmp_path, None)
    assert "kb_search" not in {t.name for t in reg.tools}


# ---------- webui ----------

def test_webui_kb_endpoints(tmp_path, monkeypatch):
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "test-token")
    store = KnowledgeStore(tmp_path / "kb.db")
    store.add("คู่มือ", "รัน docker compose up -d")
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text("discord:\n  token_env: DISCORD_BOT_TOKEN\n", encoding="utf-8")
    gw = SimpleNamespace(
        cfg=SimpleNamespace(
            webui=SimpleNamespace(enabled=True, host="127.0.0.1", port=0, token=""),
            llm=SimpleNamespace(model="auto", base_url="http://x/v1"),
            mcp_servers={}, knowledge=KnowledgeCfg(),
        ),
        cfg_path=str(cfg_path),
        registry=SimpleNamespace(tools=[], ctx=SimpleNamespace(knowledge=store)),
        agent=SimpleNamespace(stats=None),
    )

    async def flow():
        ui = WebUI(gw)
        runner = web.AppRunner(ui._make_app())
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        base = f"http://127.0.0.1:{runner.addresses[0][1]}"
        try:
            async with aiohttp.ClientSession() as s:
                async with s.get(f"{base}/api/kb/search", params={"q": "docker"}) as r:
                    j = await r.json()
                    assert r.status == 200
                    assert j["results"][0]["title"] == "คู่มือ"
                async with s.get(f"{base}/api/kb/doc", params={"id": "1"}) as r:
                    assert (await r.json())["content"].startswith("รัน docker")
                async with s.get(f"{base}/api/kb/doc", params={"id": "9"}) as r:
                    assert r.status == 404
                async with s.post(f"{base}/api/kb/delete", json={"id": 1}) as r:
                    assert (await r.json())["deleted"] is True
                async with s.get(f"{base}/api/status") as r:
                    assert (await r.json())["knowledge docs"] == 0
        finally:
            await runner.cleanup()

    asyncio.run(flow())


def test_webui_kb_endpoints_disabled(tmp_path, monkeypatch):
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "test-token")
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text("discord:\n  token_env: DISCORD_BOT_TOKEN\n", encoding="utf-8")
    gw = SimpleNamespace(
        cfg=SimpleNamespace(
            webui=SimpleNamespace(enabled=True, host="127.0.0.1", port=0, token=""),
            llm=SimpleNamespace(model="auto", base_url="http://x/v1"),
            mcp_servers={}, knowledge=KnowledgeCfg(),
        ),
        cfg_path=str(cfg_path),
        registry=SimpleNamespace(tools=[], ctx=SimpleNamespace(knowledge=None)),
        agent=SimpleNamespace(stats=None),
    )

    async def flow():
        ui = WebUI(gw)
        runner = web.AppRunner(ui._make_app())
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        base = f"http://127.0.0.1:{runner.addresses[0][1]}"
        try:
            async with aiohttp.ClientSession() as s:
                async with s.get(f"{base}/api/kb/search", params={"q": "x"}) as r:
                    assert r.status == 404
        finally:
            await runner.cleanup()

    asyncio.run(flow())


# ---------- uploads ----------

def test_save_upload_writes_and_indexes(tmp_path):
    inbox = tmp_path / "inbox"
    store = KnowledgeStore(tmp_path / "kb.db", import_dirs=[inbox])

    doc = store.save_upload("runbook.md", "# Deploy runbook\nstep 1: pull image".encode(), 1_000_000)
    assert doc["source"] == str(inbox / "runbook.md")
    assert doc["title"] == "Deploy runbook"          # first heading wins
    assert (inbox / "runbook.md").exists()
    assert store.search("runbook")

    again = store.save_upload("runbook.md", "# Deploy runbook\nstep 2: restart".encode(), 1_000_000)
    assert again["id"] == doc["id"] and store.count() == 1   # same path upserts
    assert "step 2" in store.get(doc["id"])["content"]


def test_save_upload_strips_paths_and_rejects_bad_files(tmp_path):
    inbox = tmp_path / "inbox"
    store = KnowledgeStore(tmp_path / "kb.db", import_dirs=[inbox])

    doc = store.save_upload("../../evil.md", b"# safe", 1_000_000)
    assert doc["source"] == str(inbox / "evil.md")
    assert not (tmp_path / "evil.md").exists()

    for name, data, cap in [("x.pdf", b"pdf", 1_000_000),
                            ("x.md", b"", 1_000_000),
                            ("big.md", b"x" * 2048, 1024),
                            (".hidden.md", b"x", 1_000_000)]:
        with pytest.raises(ValueError):
            store.save_upload(name, data, cap)


def test_save_upload_without_import_dir(tmp_path):
    store = KnowledgeStore(tmp_path / "kb.db")
    with pytest.raises(ValueError, match="import dir"):
        store.save_upload("a.md", b"# a", 1000)


def test_webui_kb_upload_and_list(tmp_path, monkeypatch):
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "test-token")
    inbox = tmp_path / "knowledge"
    store = KnowledgeStore(tmp_path / "kb.db", import_dirs=[inbox])
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text("discord:\n  token_env: DISCORD_BOT_TOKEN\n", encoding="utf-8")
    gw = SimpleNamespace(
        cfg=SimpleNamespace(
            webui=SimpleNamespace(enabled=True, host="127.0.0.1", port=0, token=""),
            llm=SimpleNamespace(model="auto", base_url="http://x/v1"),
            mcp_servers={}, knowledge=KnowledgeCfg(max_upload_mb=1),
        ),
        cfg_path=str(cfg_path),
        registry=SimpleNamespace(tools=[], ctx=SimpleNamespace(knowledge=store)),
        agent=SimpleNamespace(stats=None),
    )

    async def flow():
        ui = WebUI(gw)
        runner = web.AppRunner(ui._make_app())
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        base = f"http://127.0.0.1:{runner.addresses[0][1]}"
        try:
            async with aiohttp.ClientSession() as s:
                fd = aiohttp.FormData()
                fd.add_field("file", "# Uploaded notes\nremember the milk".encode(),
                             filename="notes.md", content_type="text/markdown")
                async with s.post(f"{base}/api/kb/upload", data=fd) as r:
                    j = await r.json()
                    assert r.status == 200
                    assert j["count"] == 1 and len(j["saved"]) == 1
                    assert j["saved"][0]["source"] == str(inbox / "notes.md")
                    assert j["errors"] == []

                async with s.get(f"{base}/api/kb/list") as r:
                    j = await r.json()
                    assert [d["title"] for d in j["docs"]] == ["Uploaded notes"]

                fd = aiohttp.FormData()
                fd.add_field("file", b"nope", filename="bad.pdf", content_type="application/pdf")
                async with s.post(f"{base}/api/kb/upload", data=fd) as r:
                    j = await r.json()
                    assert j["saved"] == [] and len(j["errors"]) == 1
                    assert "bad.pdf" in j["errors"][0]

                async with s.post(f"{base}/api/kb/upload", json={"x": 1}) as r:
                    assert r.status == 400
        finally:
            await runner.cleanup()

    asyncio.run(flow())


def test_delete_removes_the_imported_file(tmp_path):
    inbox = tmp_path / "inbox"
    store = KnowledgeStore(tmp_path / "kb.db", import_dirs=[inbox])
    doc = store.save_upload("gone.md", b"# Gone\nwill vanish", 10_000)
    assert (inbox / "gone.md").exists()

    assert store.delete(doc["id"]) is True
    assert not (inbox / "gone.md").exists(), "reload would import the doc back"
    assert store.import_dirs_now() == (0, 0, 0)
    assert store.count() == 0


def test_delete_keeps_files_outside_import_dirs(tmp_path):
    outside = tmp_path / "elsewhere.md"
    outside.write_text("# Outside\nkeep me", encoding="utf-8")
    store = KnowledgeStore(tmp_path / "kb.db", import_dirs=[tmp_path / "inbox"])
    doc = store.add("Outside", outside.read_text(), source=str(outside))

    assert store.delete(doc) is True
    assert outside.exists()
