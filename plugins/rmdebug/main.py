"""TEMP: dump the plugin manager's per-plugin config lookup.

ctx.config = cfg.plugins.config[<name>] -- prints the *whole* plugins.config
block so we can see where the redmine block actually lives.
"""

from bot.plugin_api import Plugin as BasePlugin, PluginTool


class Plugin(BasePlugin):
    def setup(self):
        cfg = self.ctx.config or {}
        masked = {}
        for k, v in cfg.items():
            masked[k] = (str(v)[:8] + "..." if "key" in k and isinstance(v, str) and len(str(v)) > 8 else v)
        self.dump = masked

    async def _t(self, args, session):
        import json
        return json.dumps(self.dump, ensure_ascii=False, default=str)

    def tools(self):
        return [PluginTool("rm_cfg", "dump this plugin's ctx.config",
                           {"type": "object", "properties": {},
                            "additionalProperties": False}, self._t)]
