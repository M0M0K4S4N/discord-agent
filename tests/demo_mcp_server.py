"""Demo MCP server (stdio) used by the bridge test: real subprocess, real protocol."""

import base64

try:  # mcp 2.x renamed FastMCP -> MCPServer
    from mcp.server.mcpserver import Image, MCPServer as _Server
except ImportError:  # mcp 1.x fallback
    from mcp.server.fastmcp import FastMCP as _Server, Image

mcp = _Server("demo")

# 1x1 PNG used by the bridge image test
PIXEL_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")


@mcp.tool()
def echo(text: str) -> str:
    """Echo the text back."""
    return f"echo: {text}"


@mcp.tool()
def add(a: int, b: int) -> int:
    """Add two integers."""
    return a + b


@mcp.tool()
def pixel() -> Image:
    """Return a tiny PNG image (exercises image content blocks)."""
    return Image(data=PIXEL_PNG, format="png")


if __name__ == "__main__":
    mcp.run()
