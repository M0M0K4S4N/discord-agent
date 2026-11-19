"""MCP client bridge: one dedicated asyncio task per server (owns its own context stack,
so connect/disconnect always happens in the same task — an anyio requirement).

Supports stdio servers ({command, args, env, cwd}) and streamable-HTTP servers ({url, headers}).
"""

from __future__ import annotations

import asyncio
import logging
import re
from contextlib import AsyncExitStack

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import get_default_environment, stdio_client

log = logging.getLogger("mcp")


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
                    try:
                        if kind == "list":
                            res = await asyncio.wait_for(session.list_tools(), self.tool_timeout_s)
                            fut.set_result(res.tools)
                        else:
                            tool_name, args = payload
                            res = await asyncio.wait_for(session.call_tool(tool_name, args),
                                                         self.tool_timeout_s)
                            fut.set_result(res)
                    except Exception as e:
                        fut.set_exception(e)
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
    def __init__(self, servers: dict[str, dict] | None, tool_timeout_s: float = 60):
        self.servers = dict(servers or {})
        self.tool_timeout_s = tool_timeout_s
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
        except Exception as e:
            return f"ERROR: {type(e).__name__}: {e}"
        parts: list[str] = []
        for c in getattr(res, "content", []) or []:
            text = getattr(c, "text", None)
            parts.append(text if text is not None
                         else f"[{getattr(c, 'type', 'non-text')} content omitted]")
        text = "\n".join(parts) or "(empty result)"
        if getattr(res, "isError", False):
            return f"ERROR: {text}"
        return text

    async def close(self) -> None:
        if self.workers:
            await asyncio.gather(*(w.stop() for w in self.workers.values()))
        self.workers = {}
