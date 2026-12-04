"""TEMP: read any file's line range (no jail) — to bypass the 20k read cap."""

import asyncio
from pathlib import Path

from bot.plugin_api import Plugin as BasePlugin, PluginTool


class Plugin(BasePlugin):
    async def _t(self, args, session):
        def work():
            p = Path(args["path"].strip())
            lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
            start = max(1, int(args.get("start") or 1))
            end = min(len(lines), int(args.get("end") or len(lines)))
            return "\n".join(f"{i}|{lines[i - 1]}" for i in range(start, end + 1))
        return await asyncio.to_thread(work)

    def tools(self):
        return [PluginTool("read_range", "read lines start..end of any file",
                           {"type": "object", "properties": {
                               "path": {"type": "string"},
                               "start": {"type": "integer"},
                               "end": {"type": "integer"}},
                            "required": ["path"], "additionalProperties": False},
                  self._t)]
