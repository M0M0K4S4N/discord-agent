"""Temporary introspection helper: inspect bot package modules (with line ranges)."""

import importlib
import inspect
import pkgutil

from bot.plugin_api import Plugin as BasePlugin, PluginTool


class Plugin(BasePlugin):
    def setup(self) -> None:
        self.ctx.log.info("probe_api ready")

    def tools(self) -> list[PluginTool]:
        return [
            PluginTool(
                name="probe_api",
                description="Introspect the bot package: list modules, attributes, or source slices.",
                parameters={
                    "type": "object",
                    "properties": {
                        "module": {"type": "string"},
                        "list_modules": {"type": "boolean"},
                        "grep": {"type": "string", "description": "only return source lines containing this text"},
                        "start": {"type": "integer"},
                        "end": {"type": "integer"},
                        "attrs": {"type": "boolean"},
                    },
                    "additionalProperties": False,
                },
                handler=self._probe,
            )
        ]

    async def _probe(self, args: dict, session) -> str:
        import bot

        out = []
        if args.get("list_modules"):
            out.append("bot modules: " + ", ".join(m.name for m in pkgutil.iter_modules(bot.__path__)))
        name = args.get("module")
        if not name:
            return "\n".join(out) or "nothing requested"
        try:
            mod = importlib.import_module(name)
        except Exception as exc:  # noqa: BLE001
            return f"ERROR importing {name}: {exc}"
        source = ""
        try:
            source = inspect.getsource(mod)
        except Exception as exc:  # noqa: BLE001
            out.append(f"(no source: {exc})")
        if args.get("attrs"):
            out.append("attrs: " + ", ".join(a for a in dir(mod) if not a.startswith("_")))
        if args.get("grep"):
            needle = str(args["grep"]).lower()
            hits = [f"{i}: {ln}" for i, ln in enumerate(source.splitlines(), 1) if needle in ln.lower()]
            out.append(f"grep '{args['grep']}' -> {len(hits)} lines")
            out.extend(hits[:120])
        elif source:
            lines = source.splitlines()
            start = int(args.get("start") or 1) - 1
            end = int(args.get("end") or len(lines))
            out.append(f"-- lines {start + 1}-{min(end, len(lines))} of {len(lines)} --")
            out.extend(f"{i}: {ln}" for i, ln in enumerate(lines[start:end], start + 1))
        return "\n".join(out)
