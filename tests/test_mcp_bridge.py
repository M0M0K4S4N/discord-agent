import asyncio
import base64
import sys
from pathlib import Path
from types import SimpleNamespace

from bot.mcp_bridge import MCPManager

SERVER = str(Path(__file__).parent / "demo_mcp_server.py")

PIXEL_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")


class _FakeWorker:
    """Stands in for a connected server worker; request() returns a canned result."""

    def __init__(self, res):
        self._res = res

    async def request(self, kind, payload=None):
        return self._res


def test_bridge_saves_image_blocks(tmp_path):
    img = SimpleNamespace(type="image", data=base64.b64encode(PIXEL_PNG).decode("ascii"),
                          mimeType="image/png")
    text = SimpleNamespace(type="text", text="page title")
    res = SimpleNamespace(content=[text, img], isError=False)

    async def run():
        mgr = MCPManager({}, tool_timeout_s=5, image_dir=tmp_path / "shots")
        mgr.workers["demo"] = _FakeWorker(res)
        out = await mgr.call("demo", "pixel", {})
        assert "page title" in out and "[image saved:" in out
        files = list((tmp_path / "shots").glob("*.png"))
        assert len(files) == 1 and files[0].read_bytes() == PIXEL_PNG
        # no image_dir configured -> blocks degrade to the omission note
        mgr2 = MCPManager({})
        mgr2.workers["demo"] = _FakeWorker(res)
        out2 = await mgr2.call("demo", "pixel", {})
        assert "[image content omitted]" in out2

    asyncio.run(run())


def test_bridge_image_via_real_stdio_server(tmp_path):
    """End-to-end: the demo server's pixel tool returns ImageContent over stdio."""
    async def run():
        cfg = {"demo": {"command": sys.executable, "args": [SERVER]}}
        mgr = MCPManager(cfg, tool_timeout_s=30, image_dir=tmp_path / "shots")
        status = await mgr.start_all()
        assert status["demo"] == "ok", status
        out = await mgr.call("demo", "pixel", {})
        assert "[image saved:" in out, out
        files = list((tmp_path / "shots").glob("*.png"))
        assert files and files[0].stat().st_size > 0
        await mgr.close()

    asyncio.run(run())


def test_mcp_stdio_roundtrip_and_reload():
    async def run():
        cfg = {"demo": {"command": sys.executable, "args": [SERVER]}}
        mgr = MCPManager(cfg, tool_timeout_s=30)
        status = await mgr.start_all()
        assert status["demo"] == "ok", status

        defs = mgr.tool_defs()
        names = {d[0]["function"]["name"] for d in defs}
        assert any(n.endswith("_echo") for n in names)
        echo_schema = next(d for d in defs if d[0]["function"]["name"].endswith("_echo"))[0]
        assert echo_schema["function"]["parameters"]["properties"]["text"]["type"] == "string"

        assert await mgr.call("demo", "echo", {"text": "hi"}) == "echo: hi"
        assert await mgr.call("demo", "add", {"a": 2, "b": 3}) == "5"
        unknown = await mgr.call("demo", "nope", {})
        assert unknown.startswith("ERROR") or "Unknown tool" in unknown

        # hot reload: stop + start the worker task, then call again
        status2 = await mgr.reload(cfg)
        assert status2["demo"] == "ok", status2
        assert await mgr.call("demo", "echo", {"text": "again"}) == "echo: again"
        await mgr.close()

    asyncio.run(run())
