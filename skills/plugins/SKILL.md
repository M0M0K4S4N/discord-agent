---
name: plugins
description: Create and manage in-process plugins that add new tools to this bot
---

# Plugins

You can extend yourself by writing plugins — Python modules that run inside the bot
and register new tools. Use this when the user asks for a capability you do not have.
`plugins/hello/` is a minimal working template: read it before writing your first one.

## Layout

```
plugins/<name>/
  plugin.yaml   # api_version: 1, entry: main.py (auto-created if omitted)
  main.py       # must define class Plugin (subclass of bot.plugin_api.Plugin)
  data/         # your scratch space (ctx.dir / "data") — create on demand
```

## API

```python
from bot.plugin_api import API_VERSION, Plugin as BasePlugin, PluginContext, PluginTool

class Plugin(BasePlugin):
    def setup(self): ...        # once after load; raising here fails the load
    def teardown(self): ...     # on unload/reload/shutdown — stop what you started
    def tools(self): ...        # list[PluginTool] — new OpenAI tools the bot can call
    def tasks(self): ...        # list of async callables, started after READY,
                                # cancelled on unload — use for loops/timers
    def on_message(self, author, text): ...  # observer for messages the bot answers

# PluginTool(name, description, parameters=<OpenAI JSON schema>, handler)
# handler(args: dict, session) -> str   # session has .session_key and .user_id
# ctx: ctx.name / ctx.dir / ctx.log (logging.Logger) / ctx.config (dict)
# ctx.config comes from config.yaml: plugins.config.<name>
```

## Rules

- Code, comments and user-facing strings: ENGLISH.
- NEVER import `discord`, read `config.yaml`/`.env`, or touch tokens — plugins get
  no gateway access by design.
- Tool names must be unique across the whole bot (built-ins included).
- `teardown()` must stop everything `setup()`/`tasks()` started.
- Slow/looping work belongs in `tasks()`, never blocking `setup()` or `on_message()`.
- ASK the user before rewriting or deleting plugins you did not create.

## Workflow

1. `plugin_read("hello")` to see the template, `plugin_list` for current state.
2. `plugin_create(name, files)` where `files` = `{relative path: full content}`.
   This saves a pending revision without running it. For changes, send only files
   you want to replace. A new submission supersedes the previous pending revision.
3. Report the revision ID and approval command. Set `notify_admin: true` on
   submission only if the user asks to tag admins. For an existing draft, use
   `plugin_request_approval(name)` instead. Never claim a draft is usable.
4. Only a Discord admin can approve the exact revision. Until then an existing
   plugin keeps using its active version. `plugin_read` defaults to the draft;
   use the revision ID to read a specific snapshot. `plugin_reload` never
   activates a pending revision. `plugin_delete` is admin-only.
