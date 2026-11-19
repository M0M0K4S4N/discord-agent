import asyncio
import sys
from pathlib import Path

from bot.mcp_bridge import MCPManager

SERVER = str(Path(__file__).parent / "demo_mcp_server.py")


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
