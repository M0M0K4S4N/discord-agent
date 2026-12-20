import asyncio
from types import SimpleNamespace as NS

from aiohttp.test_utils import TestClient, TestServer

from bot import webui


def test_react_admin_file_routes(tmp_path, monkeypatch):
    build = tmp_path / "dist"
    assets = build / "assets"
    assets.mkdir(parents=True)
    monkeypatch.setattr(webui, "ADMIN_DIST", build)
    ui = webui.WebUI(NS(cfg=NS(webui=NS(token="fixture"))))

    async def flow():
        async with TestClient(TestServer(ui._make_app())) as client:
            response = await client.get("/admin/", allow_redirects=False)
            assert response.status == 302 and response.headers["Location"] == "/"
            (build / "index.html").write_text('<script src="/admin/assets/index-hash.js"></script>')
            (assets / "index-hash.js").write_text("export {}")
            outside = tmp_path / "private.js"
            outside.write_text("not a bundle")
            (assets / "linked.js").symlink_to(outside)
            page = await client.get("/admin/")
            assert page.status == 200 and "no-cache" in page.headers["Cache-Control"]
            assert "/admin/assets/index-hash.js" in await page.text()
            js = await client.get("/admin/assets/index-hash.js")
            assert js.status == 200 and js.headers["X-Content-Type-Options"] == "nosniff"
            assert await js.text() == "export {}"
            assert (await client.get("/admin/assets/linked.js")).status == 404
            assert (await client.get("/admin/assets/missing.js")).status == 404
            assert (await client.get("/admin/assets/.env")).status == 404
            root = await client.get("/", allow_redirects=False)
            assert root.status == 302 and root.headers["Location"] == "/admin/"
            assert "no-store" in root.headers["Cache-Control"]
            assert (await client.get("/api/config/schema")).status == 401
            schema = await client.get("/api/config/schema", headers={"X-Auth": "fixture"})
            assert schema.status == 200
            assert await schema.json() == {"fields": [list(row) for row in webui.FORM_FIELDS],
                                           "slash_commands": list(webui.SLASH_COMMANDS)}
            assert (await client.get("/api/status")).status == 401
            assert (await client.get("/api/skills")).status == 401

    asyncio.run(flow())
