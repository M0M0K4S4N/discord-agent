import asyncio
from types import SimpleNamespace as NS

from aiohttp.test_utils import TestClient, TestServer

from bot.skills import SkillRegistry
from bot.webui import WebUI


AUTH = {"X-Auth": "test-token"}
BASE = "/api/skills"


def markdown(name, description="Workflow"):
    return f"---\nname: {name}\ndescription: {description}\n---\n\nInstructions here.\n"


def make_ui(roots, token="test-token"):
    skills = SkillRegistry(roots)
    skills.reload()
    return WebUI(NS(skills=skills, cfg=NS(webui=NS(token=token))))


def test_skill_admin_roundtrip(tmp_path):
    root = tmp_path / "skills"
    ui = make_ui([root])
    registry = ui.gateway.skills

    async def flow():
        async with TestClient(TestServer(ui._make_app())) as client:
            assert (await client.get(BASE)).status == 401
            assert (await client.get(BASE, params={"token": "test-token"})).status == 401
            assert (await client.post(BASE, json={})).status == 401
            assert (await client.post(BASE, headers=AUTH, json={"folder": "../escape", "content": markdown("new")})).status == 400
            assert (await client.post(BASE, headers=AUTH, json={"folder": "bad", "content": "not YAML"})).status == 400
            response = await client.post(BASE, headers=AUTH, json={"folder": "guide", "content": markdown("guide")})
            assert response.status == 201
            state = await response.json()
            route = f"{BASE}/{state['id']}"
            path = root / "guide/SKILL.md"
            assert path.read_text() == markdown("guide")
            assert registry.get("guide") == "# skill: guide\n\nInstructions here."
            assert (await client.post(BASE, headers=AUTH, json={"folder": "duplicate", "content": markdown("guide")})).status == 409
            assert (await client.put(route, json={})).status == 401
            response = await client.get(route, headers=AUTH)
            assert response.headers["Cache-Control"] == "no-store"
            assert await response.json() == state
            edited = markdown("better-guide", "Updated workflow")
            update = {"revision": state["revision"], "content": edited}
            response = await client.put(route, headers=AUTH, json=update)
            assert response.status == 200
            state = await response.json()
            assert path.read_text() == edited and registry.names() == ["better-guide"]
            assert (await client.put(route, headers=AUTH, json=update)).status == 409

            attachment = path.parent / "reference.txt"
            attachment.write_text("Keep me")
            response = await client.put(route, headers=AUTH, json={"revision": state["revision"], "enabled": False})
            assert response.status == 200
            state = await response.json()
            assert not state["enabled"] and state["content"] == edited
            assert not path.exists() and attachment.read_text() == "Keep me"
            assert SkillRegistry([root]).reload() == 0
            rows = (await (await client.get(BASE, headers=AUTH)).json())["skills"]
            assert rows == [{"id": state["id"], "name": "better-guide", "description": "Updated workflow", "enabled": False}]
            response = await client.put(route, headers=AUTH, json={"revision": state["revision"], "enabled": True})
            assert response.status == 200 and (await response.json())["enabled"]
            assert registry.names() == ["better-guide"] and path.read_text() == edited

    asyncio.run(flow())


def test_skill_admin_restricts_paths_and_unconfigured_access(tmp_path):
    root = tmp_path / "skills"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    target = outside / "SKILL.md"
    target.write_text(markdown("outside"))
    (root / "unsafe-folder").symlink_to(outside, target_is_directory=True)
    folder = root / "unsafe-file"
    folder.mkdir()
    (folder / "SKILL.md").symlink_to(target)
    ui = make_ui([root])

    async def flow():
        async with TestClient(TestServer(make_ui([root], "")._make_app())) as client:
            assert (await client.get(BASE)).status == 403
            assert (await client.post(BASE, json={})).status == 403
        async with TestClient(TestServer(ui._make_app())) as client:
            assert await (await client.get(BASE, headers=AUTH)).json() == {"skills": []}
            assert (await client.get(BASE + "/unknown", headers=AUTH)).status == 404
            assert (await client.post(BASE, headers=AUTH, json={"folder": "unsafe-folder", "content": markdown("new")})).status == 409
        assert target.read_text() == markdown("outside")

    asyncio.run(flow())
