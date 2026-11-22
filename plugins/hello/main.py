"""Example plugin: registers a single `roll_dice` tool.

This is the template agent-created plugins start from — read it with
plugin_read("hello") before writing your own.
"""

import random
import re

from bot.plugin_api import Plugin as BasePlugin, PluginContext, PluginTool

DICE_RE = re.compile(r"(\d{1,2})?d(\d{1,3})")


class Plugin(BasePlugin):
    def setup(self) -> None:
        self.ctx.log.info("hello plugin ready")

    def tools(self) -> list[PluginTool]:
        return [
            PluginTool(
                name="roll_dice",
                description="Roll dice in NdM notation (e.g. 2d6). Example plugin tool.",
                parameters={
                    "type": "object",
                    "properties": {
                        "dice": {"type": "string", "description": "NdM; default 1d6"},
                    },
                    "additionalProperties": False,
                },
                handler=self._roll,
            )
        ]

    async def _roll(self, args: dict, session) -> str:
        spec = str(args.get("dice") or "1d6").strip().lower()
        m = DICE_RE.fullmatch(spec)
        if not m:
            return "ERROR: dice must look like NdM (e.g. 2d6)"
        n, sides = int(m.group(1) or 1), int(m.group(2))
        rolls = [random.randint(1, sides) for _ in range(min(n, 12))]
        return f"{spec} -> {rolls} = {sum(rolls)}"
