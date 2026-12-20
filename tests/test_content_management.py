import asyncio
import re
import shutil
import subprocess
from types import SimpleNamespace as NS

import pytest
from aiohttp.test_utils import TestClient, TestServer

from bot.identity import IdentityStore
from bot.knowledge import KnowledgeStore
from bot import webui
from bot.webui import WebUI


def make_ui(root, store, token="test-token"):
    identity = IdentityStore(root / "custom-system.md", root / "custom-soul.md")
    ctx = NS(workspace=root / "workspace", cfg=NS(memory=NS(file="notes.md")), knowledge=store)
    return WebUI(NS(agent=NS(identity=identity, stats=None), registry=NS(ctx=ctx, tools=[]),
                    cfg=NS(webui=NS(token=token), llm=NS(model="test", base_url=""), mcp_servers={})))


def test_content_api_roundtrip(tmp_path):
    store = KnowledgeStore(tmp_path / "test.db")
    ui = make_ui(tmp_path, store)

    async def flow():
        auth = {"X-Auth": "test-token"}
        async with TestClient(TestServer(ui._make_app())) as c:
            for name, path in (("system", tmp_path / "custom-system.md"),
                               ("soul", tmp_path / "custom-soul.md"),
                               ("memory", tmp_path / "workspace/notes.md")):
                endpoint = f"/api/editor/{name}"
                assert (await c.get(endpoint)).status == 401
                assert (await c.put(endpoint, json={})).status == 401
                r = await c.get(endpoint, headers=auth)
                assert r.headers["Cache-Control"] == "no-store"
                original = await r.json()
                assert original["content"] == "" and original["filename"] == path.name
                body = {"content": f"# {name} ภาษาไทย\n", "revision": original["revision"]}
                assert (await c.put(endpoint, headers=auth, json=body)).status == 200
                assert path.read_text() == body["content"]
                assert (await c.put(endpoint, headers=auth, json=body)).status == 409
            identity = ui.gateway.agent.identity
            assert identity.label == "SYSTEM+SOUL"
            assert identity.current.system_md == "# system ภาษาไทย"
            assert identity.current.soul_md == "# soul ภาษาไทย"
            assert (await c.get("/api/editor/config.yaml", headers=auth)).status == 404
            endpoint = "/api/kb/manage"
            body = dict(title="Guide", content="Deploy here", category="Ops", tags="deploy")
            assert (await c.put(endpoint, json=body)).status == 401
            r = await c.put(endpoint, headers=auth, json=body)
            assert r.status == 201
            doc = await r.json()
            assert (await c.put(endpoint, headers=auth, json={**body, "id": doc["id"]})).status == 409
            r = await c.put(endpoint, headers=auth, json={**body, "id": doc["id"],
                            "original": body, "content": "Updated procedure"})
            assert r.status == 200
            assert store.search("procedure")[0]["id"] == doc["id"]
            r = await c.get(endpoint, headers=auth, params={"category": "Ops", "q": "procedure", "limit": 1})
            data = await r.json()
            assert data["docs"][0]["id"] == doc["id"] and data["total"] == 1
            assert data["categories"] == [{"category": "Ops", "count": 1}]
            r = await c.get(endpoint, headers=auth, params={"category": "", "offset": 1})
            assert (await r.json())["docs"] == []
            assert (await c.post("/api/kb/delete", headers=auth, json={"id": doc["id"]})).status == 200
            assert store.get(doc["id"]) is None

    try:
        asyncio.run(flow())
    finally:
        store.close()


def test_imported_document_edit_survives_reload(tmp_path):
    folder = tmp_path / "knowledge"
    folder.mkdir()
    path = folder / "intro.md"
    path.write_text("# Original\nOriginal text\n")
    db = tmp_path / "test.db"
    store = KnowledgeStore(db, import_dirs=[folder])
    assert store.import_dirs_now() == (1, 0, 0)
    doc_id = store.list()[0]["id"]
    store.save_managed(doc_id, "Human title", "# Edited\nNew text\n", "handbook", "Ops")
    assert path.read_text() == "# Edited\nNew text\n"
    assert store.import_dirs_now() == (0, 0, 1)
    path.write_text("# External update\nExternal text\n")
    with pytest.raises(ValueError, match="Source file changed"):
        store.save_managed(doc_id, "Human title", "Overwrite", "handbook", "Ops")
    assert store.import_dirs_now() == (0, 1, 0)
    store.close()
    store = KnowledgeStore(db, import_dirs=[folder])
    doc = store.get(doc_id)
    assert doc is not None
    assert (doc["title"], doc["category"], doc["tags"]) == ("Human title", "Ops", "handbook")
    assert store.search("External text")[0]["id"] == doc_id
    store.close()


def test_webui_script_parses(tmp_path, monkeypatch):
    monkeypatch.setattr(webui, "ADMIN_DIST", tmp_path / "missing-build")
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable")

    async def flow():
        async with TestClient(TestServer(make_ui(tmp_path, None)._make_app())) as c:
            page = await (await c.get("/")).text()
            script = re.search(r"<script>(.*?)</script>", page, flags=re.S)
            assert script is not None
            subprocess.run([node, "--check", "-"], input=script[1], text=True, check=True)

    asyncio.run(flow())
