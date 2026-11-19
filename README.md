# discord-agent-bot

Lightweight self-hosted Discord agent gateway, Hermes-style:

- **Discord gateway** (discord.py) — DMs, mention-gated guild channels, auto-thread per conversation, slash commands
- **Any OpenAI-compatible LLM** — vLLM, Ollama (`/v1`), Hermes gateway, OpenAI, ... (`/v1/chat/completions` + tool calling)
- **Skills** — drop a `SKILL.md` folder into `skills/`, then `/reload`; the catalog goes into the system prompt and the agent loads full bodies on demand via `read_skill`
- **MCP tools** — stdio (`command/args`) and streamable-HTTP (`url`) servers in `config.yaml`, hot-reloaded via `/reload`
- **Built-in tools** — `web_fetch`, `web_search`, `read_file`/`write_file`/`list_files` (jailed to `workspace/`), optional admin-only `run_shell`

No database, no queue: per-channel session history lives in memory and is capped by `agent.max_history`.

## Quick start

```bash
uv sync
cp config.yaml.example config.yaml   # local config (gitignored) — edit as needed
cp .env.example .env                 # put DISCORD_BOT_TOKEN (and LLM_API_KEY if needed) in .env
uv run python main.py
```

Discord dev portal (https://discord.com/developers/applications):

1. New Application → Bot → copy the token into `.env` as `DISCORD_BOT_TOKEN`.
2. Bot page → Privileged Gateway Intents → enable **Message Content Intent**.
3. OAuth2 URL Generator → scopes `bot` + `applications.commands`; permissions: View Channels, Send Messages, Send Messages in Threads, Create Public Threads, Embed Links, Attach Files, Read Message History.
4. Open the invite URL, add the bot to your server.
5. In `config.yaml`, set `discord.admin_users: ["<your Discord user id>"]` so you can use `/reload`.

Point `llm.base_url` at any OpenAI-compatible endpoint that honors the `tools` parameter and set `llm.model` to a model id it serves (some gateways don't expose `GET /v1/models` — just set the id directly, e.g. `auto`). Keyless local servers work with an empty `LLM_API_KEY`.

## Adding skills

```
skills/
  my-skill/
    SKILL.md     # frontmatter: name, description; body: instructions
```

Then `/reload` in Discord. Skills are instructions (not code) — the agent reads them via the `read_skill` tool only when relevant, so the prompt stays small.

## Adding MCP servers

```yaml
mcp:
  servers:
    filesystem:
      command: npx
      args: ["-y", "@modelcontextprotocol/server-filesystem", "./workspace"]
    remote:
      url: https://example.com/mcp
```

Then `/reload`. Tools appear as `mcp_<server>_<tool>` in the agent's tool list.

## Identity: SYSTEM.md / SOUL.md

Two optional files next to `config.yaml` separate *instructions* from *persona*:

- `SYSTEM.md` — the system prompt. When present it replaces `agent.system_prompt`.
- `SOUL.md` — the persona (character, voice, values). Appended to the prompt as a `# Who you are (soul)` section.

Both are optional; missing files fall back to the default prompt with no persona.
Paths are configurable:

```yaml
identity:
  system_file: SYSTEM.md
  soul_file: SOUL.md
```

Start from `SYSTEM.md.example` / `SOUL.md.example`. Edits apply to **live conversations automatically** — the system prompt is re-synced every message, no `/reset` needed (`/reload` also re-reads them and reports `identity: SYSTEM+SOUL`).

## Slash commands

- `/skills` — list installed skills
- `/tools` — list available tools (🔒 = admin-only)
- `/reset` — clear this channel's conversation memory
- `/reload` — re-read config.yaml, skills and MCP servers (admin)

## Security notes

- Set `discord.allow_users` to lock the bot to specific people; `allow_guilds` limits servers.
- `run_shell` is disabled by default; when enabled it is admin-only and jailed to `workspace/`.
- MCP servers can execute arbitrary code — only add servers you trust.
- File tools are path-jailed to `workspace/` and cannot escape it.

## Tests

```bash
uv run pytest -q
```

Covers: skills parsing/hot-reload, identity (SYSTEM.md/SOUL.md injection + live re-sync),
agent loop (tool calls, history trim, iteration cap),
tool dispatch (file jail, admin gate), and a real MCP stdio round-trip (spawn → list → call → reload → call).
