"""MCP client bridge: one dedicated asyncio task per server (owns its own context stack,
so connect/disconnect always happens in the same task — an anyio requirement).

Supports stdio servers ({command, args, env, cwd}) and streamable-HTTP servers ({url, headers}).
"""

from __future__ import annotations

import asyncio
import base64
import logging
import re
import time
from contextlib import AsyncExitStack
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import get_default_environment, stdio_client

log = logging.getLogger("mcp")

IMAGE_MIME_EXTS = {"image/png": "png", "image/jpeg": "jpg", "image/gif": "gif", "image/webp": "webp"}


def _sanitize(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", name)[:60]


class _Worker:
    """Owns one MCP server connection inside its own task; requests go through a queue."""

    def __init__(self, name: str, cfg: dict, tool_timeout_s: float):
        self.name = name
        self.cfg = cfg
        self.tool_timeout_s = tool_timeout_s
        self.q: asyncio.Queue = asyncio.Queue()
        self.ready = asyncio.Event()
        self.fatal: Exception | None = None
        self.cached_tools: list | None = None
        self.task: asyncio.Task | None = None

    def start(self) -> None:
        self.task = asyncio.create_task(self._run(), name=f"mcp-{self.name}")

    async def _connect(self, stack: AsyncExitStack):
        if "url" in self.cfg:
            try:  # mcp 2.x
                from mcp.client.streamable_http import (
                    create_mcp_http_client,
                    streamable_http_client as http_client_ctx,
                )
            except ImportError:  # mcp 1.x fallback
                from mcp.client.streamable_http import (
                    streamablehttp_client as http_client_ctx,
                )
                create_mcp_http_client = None
            headers = self.cfg.get("headers") or {}
            kwargs: dict = {}
            if headers and create_mcp_http_client is not None:
                kwargs["http_client"] = create_mcp_http_client(headers=headers)
            return await stack.enter_async_context(
                http_client_ctx(self.cfg["url"], **kwargs)
            )
        extra = {}
        if self.cfg.get("cwd"):
            extra["cwd"] = self.cfg["cwd"]
        params = StdioServerParameters(
            command=self.cfg["command"],
            args=list(self.cfg.get("args", [])),
            env={**get_default_environment(), **(self.cfg.get("env") or {})},
            **extra,
        )
        return await stack.enter_async_context(stdio_client(params))

    async def _run(self) -> None:
        try:
            async with AsyncExitStack() as stack:
                transport = await self._connect(stack)
                read, write = transport[0], transport[1]
                session = await stack.enter_async_context(ClientSession(read, write))
                await asyncio.wait_for(session.initialize(), self.tool_timeout_s)
                tools = await asyncio.wait_for(session.list_tools(), self.tool_timeout_s)
                self.cached_tools = tools.tools
                self.ready.set()
                while True:
                    kind, payload, fut = await self.q.get()
                    if fut.cancelled():
                        continue  # caller already timed out while this request was queued
                    try:
                        if kind == "list":
                            res = (await asyncio.wait_for(session.list_tools(), self.tool_timeout_s)).tools
                        else:
                            tool_name, args = payload
                            res = await asyncio.wait_for(session.call_tool(tool_name, args),
                                                         self.tool_timeout_s)
                    except Exception as e:
                        if not fut.done():
                            fut.set_exception(e)
                    else:
                        if not fut.done():
                            fut.set_result(res)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self.fatal = e
            self.ready.set()
            log.warning("mcp server '%s' failed: %s", self.name, e)

    async def request(self, kind: str, payload=None):
        if not self.ready.is_set():
            await asyncio.wait_for(self.ready.wait(), 30)
        if self.fatal:
            raise RuntimeError(f"mcp server '{self.name}' is down: {self.fatal}")
        if self.task is None or self.task.done():
            raise RuntimeError(f"mcp server '{self.name}' stopped unexpectedly")
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        await self.q.put((kind, payload, fut))
        return await asyncio.wait_for(fut, self.tool_timeout_s + 15)

    async def stop(self) -> None:
        if self.task is None:
            return
        self.task.cancel()
        try:
            await self.task
        except asyncio.CancelledError:
            pass
        except Exception:
            pass
        self.task = None


class MCPManager:
    def __init__(self, servers: dict[str, dict] | None, tool_timeout_s: float = 60,
                 image_dir: Path | None = None):
        self.servers = dict(servers or {})
        self.tool_timeout_s = tool_timeout_s
        self.image_dir = Path(image_dir) if image_dir is not None else None
        self._image_seq = 0
        self.workers: dict[str, _Worker] = {}

    async def start_all(self) -> dict[str, str]:
        status: dict[str, str] = {}
        for name, cfg in self.servers.items():
            worker = _Worker(name, cfg, self.tool_timeout_s)
            self.workers[name] = worker
            worker.start()
            try:
                await worker.request("list")
                status[name] = "ok"
                log.info("mcp server '%s' connected (%d tools)",
                         name, len(worker.cached_tools or []))
            except Exception as e:
                status[name] = f"failed: {e}"
        return status

    async def reload(self, servers: dict[str, dict]) -> dict[str, str]:
        old, self.workers = self.workers, {}
        if old:
            await asyncio.gather(*(w.stop() for w in old.values()))
        self.servers = dict(servers or {})
        return await self.start_all()

    def tool_defs(self) -> list[tuple[dict, tuple[str, str]]]:
        out: list[tuple[dict, tuple[str, str]]] = []
        for sname, worker in self.workers.items():
            if worker.fatal or not worker.ready.is_set():
                continue
            for tool in worker.cached_tools or []:
                fname = _sanitize(f"mcp_{sname}_{tool.name}")
                params = getattr(tool, "input_schema", None) or getattr(
                    tool, "inputSchema", None) or {"type": "object", "properties": {}}
                schema = {"type": "function", "function": {
                    "name": fname,
                    "description": (tool.description or f"MCP tool {sname}/{tool.name}").strip(),
                    "parameters": params,
                }}
                out.append((schema, (sname, tool.name)))
        return out

    async def call(self, server: str, tool: str, args: dict) -> str:
        worker = self.workers.get(server)
        if worker is None:
            return f"ERROR: no mcp server named '{server}'"
        try:
            res = await worker.request("call", (tool, args))
        except TimeoutError:
            raise  # remote outcome is unknown
        except Exception as e:
            return f"ERROR: {type(e).__name__}: {e}"
        parts: list[str] = []
        saved: list[str] = []
        for c in getattr(res, "content", []) or []:
            text = getattr(c, "text", None)
            if text is not None:
                parts.append(text)
                continue
            line = self._save_image(c, server, tool)
            if line is not None:
                saved.append(line)
            else:
                parts.append(f"[{getattr(c, 'type', 'non-text')} content omitted]")
        text = "\n".join(parts + saved) or "(empty result)"
        if getattr(res, "isError", False):
            return f"ERROR: {text}"
        return text

    def _save_image(self, block, server: str, tool: str) -> str | None:
        """Persist an MCP image content block to image_dir (so the agent loop can
        inject it back into the prompt and send_file can attach it). None -> note."""
        data = getattr(block, "data", None)
        if not data or self.image_dir is None:
            return None
        try:
            raw = base64.b64decode(data)
            if not raw:
                return None
            mime = str(getattr(block, "mimeType", "") or "image/png").split(";")[0].strip().lower()
            ext = IMAGE_MIME_EXTS.get(mime, "bin")
            self.image_dir.mkdir(parents=True, exist_ok=True)
            self._image_seq += 1
            path = (self.image_dir /
                    f"{int(time.time())}_{_sanitize(server)}_{_sanitize(tool)}_"
                    f"{self._image_seq}.{ext}")
            path.write_bytes(raw)
            log.info("mcp image saved: %s (%d bytes)", path, len(raw))
            return f"[image saved: {path} ({len(raw)} bytes)]"
        except Exception as e:
            log.warning("mcp image save failed: %s", e)
            return None

    async def close(self) -> None:
        if self.workers:
            await asyncio.gather(*(w.stop() for w in self.workers.values()))
        self.workers = {}
