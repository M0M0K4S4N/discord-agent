"""Public API for in-process plugins (agent-written extensions).

A plugin is a directory under `plugins/` containing `plugin.yaml`
(api_version + entry) and a Python entry module that defines
`class Plugin(bot.plugin_api.Plugin)`. Plugins get a capability-scoped
context — no gateway, no discord, no config tokens — and register
their own OpenAI tool schemas with the bot.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable

API_VERSION = 1


@dataclass
class PluginContext:
    """Everything a plugin is allowed to touch."""

    name: str
    dir: Path                      # plugins/<name>/ — its own jail root
    log: logging.Logger            # logging.getLogger("plugin.<name>")
    config: dict = field(default_factory=dict)  # plugins.config.<name> from yaml
    source_dir: Path | None = None  # read-only code/assets; can differ from dir


@dataclass
class PluginTool:
    """A tool a plugin contributes; handler(args, session) -> str."""

    name: str
    description: str
    parameters: dict
    handler: Callable[[dict, object], Awaitable[str]]


class Plugin:
    """Base class plugins subclass. Override what you need."""

    api_version = API_VERSION

    def __init__(self, ctx: PluginContext):
        self.ctx = ctx

    def setup(self) -> None:
        """Called once after load; raising here fails the load."""

    def self_test(self) -> None:
        """Optional smoke check run at load time, before the version goes live.

        Raise on anything that means "this version is broken" — a failed config
        read, an unreachable endpoint, a missing prerequisite. Keep it fast and
        side-effect free: it also runs on every reload. The version is rejected
        and the one already running stays in place.
        """

    def teardown(self) -> None:
        """Called on unload/reload/shutdown — stop everything you started."""

    def tools(self) -> list[PluginTool]:
        return []

    def tasks(self) -> list:
        """Background loops started after the gateway is ready (cancelled on unload).

        Return either async callables (`[self._watch]`) or already-created
        coroutines (`[self._watch()]`) — both are accepted.
        """
        return []

    def on_message(self, author: str, text: str) -> None:
        """Observer: called for each user message the bot answers. Keep it fast."""
